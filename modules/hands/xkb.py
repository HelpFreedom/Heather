"""Раскладка виртуальной клавиатуры: способ wtype.

Чтобы не зависеть от того, какая раскладка включена у хозяина (английская, русская, Alt+Shift)
и что выйдет по Shift или AltGr, модуль на каждый вызов делает свою маленькую раскладку: каждому
нужному символу или служебной клавише — своя клавиша с своим кодом. Тогда «напечатать символ» —
это одно нажатие без модификаторов, а для сочетания (Ctrl+S) модификатор ставится напрямую
запросом modifiers. Так же работает wtype, им пользуются с dwl и sway.

Служебные клавиши — только из списка KEY_NAMES: комбинации самого dwl (Super+…, Print, клавиши
громкости, F19) Хизер не нажимает.
"""

from __future__ import annotations

import ctypes
import re

NO_SYMBOL = 0
MAX_KEYS = 200                     # разных клавиш в одной раскладке (коды 8…207)
_MODS = {"shift": "Shift", "ctrl": "Control", "alt": "Mod1", "caps": "Lock"}
_NO_SUPER = ("клавишей Super управляется сам dwl (окна, теги, выход) — закрыть своё окно "
             "можно hands_close")
FORBIDDEN_MODS = {"super": _NO_SUPER, "logo": _NO_SUPER, "win": _NO_SUPER, "meta": _NO_SUPER}
KEY_NAMES = {
    "enter": "Return", "return": "Return", "tab": "Tab", "esc": "Escape", "escape": "Escape",
    "backspace": "BackSpace", "delete": "Delete", "del": "Delete", "insert": "Insert",
    "home": "Home", "end": "End", "pageup": "Prior", "pgup": "Prior", "pagedown": "Next",
    "pgdn": "Next", "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "space": "space", "menu": "Menu", "apps": "Menu",
}
for _i in range(1, 13):
    KEY_NAMES[f"f{_i}"] = f"F{_i}"

_CHAR_KEYS = {"\n": "Return", "\r": "Return", "\t": "Tab", "\x1b": "Escape", "\x7f": "Delete",
              "\b": "BackSpace"}

try:
    _xkb = ctypes.CDLL("libxkbcommon.so.0")
    _xkb.xkb_utf32_to_keysym.restype = ctypes.c_int32
    _xkb.xkb_utf32_to_keysym.argtypes = [ctypes.c_uint32]
    _xkb.xkb_keysym_get_name.restype = ctypes.c_int
    _xkb.xkb_keysym_get_name.argtypes = [ctypes.c_int32, ctypes.c_char_p, ctypes.c_size_t]
    _xkb.xkb_keymap_new_from_string.restype = ctypes.c_void_p
    _xkb.xkb_keymap_new_from_string.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int,
                                                ctypes.c_int]
    _xkb.xkb_keymap_mod_get_index.restype = ctypes.c_int32
    _xkb.xkb_keymap_mod_get_index.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
except OSError:  # noqa: BLE001 - без libxkbcommon модуль печатать не сможет
    _xkb = None


class KeymapError(Exception):
    """Отказ с понятной для Хизер причиной."""


_CTX: ctypes.c_void_p | None = None


def _ctx() -> ctypes.c_void_p:
    """Контекст xkb — один на процесс."""
    global _CTX
    if _xkb is None:
        raise KeymapError("нет libxkbcommon: печатать нечем")
    if _CTX is None:
        _xkb.xkb_context_new.restype = ctypes.c_void_p
        _xkb.xkb_context_new.argtypes = [ctypes.c_int]
        _CTX = ctypes.c_void_p(_xkb.xkb_context_new(0))
    return _CTX


def char_keysym(ch: str) -> str:
    """Имя keysym для одного символа («a» → a, «й» → Cyrillic_shorti, «—» → U2014)."""
    if ch in _CHAR_KEYS:
        return _CHAR_KEYS[ch]
    if _xkb is None:
        raise KeymapError("нет libxkbcommon: печатать нечем")
    sym = _xkb.xkb_utf32_to_keysym(ord(ch))
    if sym == NO_SYMBOL:
        raise KeymapError(f"символ U+{ord(ch):04X} нельзя набрать клавиатурой — вставь его "
                          f"через hands_type с другим текстом или обойдись без него")
    buf = ctypes.create_string_buffer(64)
    _xkb.xkb_keysym_get_name(sym, buf, 64)
    return buf.value.decode("ascii")


def key_keysym(name: str) -> str:
    """Имя keysym для слова из hands_key: «enter», «f5», «left» или один символ."""
    key = name.strip()
    low = key.lower()
    if len(key) == 1:
        return char_keysym(key)
    if low in KEY_NAMES:
        return KEY_NAMES[low]
    raise KeymapError(f"не знаю клавишу «{key}». Есть: enter, tab, esc, backspace, delete, "
                      f"space, up/down/left/right, home, end, pageup, pagedown, insert, f1–f12 "
                      f"и одиночные символы")


def mod_names(parts: list[str]) -> list[str]:
    out = []
    for p in parts:
        low = p.strip().lower()
        if low in FORBIDDEN_MODS:
            raise KeymapError(f"модификатор «{p}» нельзя: {FORBIDDEN_MODS[low]}")
        if low in ("", "none"):
            continue
        if low not in _MODS:
            raise KeymapError(f"не знаю модификатор «{p}». Есть: ctrl, shift, alt")
        if _MODS[low] not in out:
            out.append(_MODS[low])
    return out


def build_keymap(symbols: list[str]) -> str:
    """Текст xkb_keymap: каждый keysym из списка (без повторов) — своя клавиша."""
    uniq = list(dict.fromkeys(symbols))
    if not uniq:
        raise KeymapError("нечего нажимать: пустой список клавиш")
    if len(uniq) > MAX_KEYS:
        raise KeymapError(f"слишком много разных клавиш ({len(uniq)}, можно до {MAX_KEYS}): "
                          f"раздели текст на части")
    for sym in uniq:
        if not re.fullmatch(r"[A-Za-z0-9_]+", sym):
            raise KeymapError(f"странное имя клавиши «{sym}»")
    codes = " ".join(f"<H{i:03d}> = {8 + i};" for i in range(len(uniq)))
    keys = " ".join(f"key <H{i:03d}> {{ [ {sym} ] }};" for i, sym in enumerate(uniq))
    return (f'xkb_keymap {{ xkb_keycodes {{ {codes} }}; '
            f'xkb_types {{ include "complete" }}; xkb_compat {{ include "complete" }}; '
            f'xkb_symbols {{ {keys} }}; }};')


def mod_masks(keymap_text: str) -> dict[str, int]:
    """Имя модификатора (Shift, Control, Mod1, Mod4) → бит в modifiers.depressed."""
    ctx = _ctx()
    km = _xkb.xkb_keymap_new_from_string(ctx, keymap_text.encode("ascii"), 1, 0)
    if not km:
        raise KeymapError("раскладку собрать не удалось")
    out = {}
    for name in ("Shift", "Lock", "Control", "Mod1", "Mod2", "Mod3", "Mod4", "Mod5"):
        idx = _xkb.xkb_keymap_mod_get_index(km, name.encode("ascii"))
        if idx >= 0:
            out[name] = 1 << idx
    return out


def parse_combo(combo: str) -> tuple[list[str], str]:
    """«ctrl+shift+t» → (["Control", "Shift"], keysym клавиши)."""
    parts = [p.strip() for p in re.split(r"\s*\+\s*", str(combo or "").strip()) if p.strip()]
    if not parts:
        raise KeymapError("пустое сочетание клавиш")
    last = parts[-1].lower()
    if last in FORBIDDEN_MODS:
        raise KeymapError(f"модификатор «{parts[-1]}» нельзя: {FORBIDDEN_MODS[last]}")
    if last in _MODS:
        raise KeymapError("в конце сочетания нужна клавиша, а не модификатор: «ctrl+s»")
    return mod_names(parts[:-1]), key_keysym(parts[-1])
