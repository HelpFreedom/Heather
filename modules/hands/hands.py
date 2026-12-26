"""Ввод и обзор окон Wayland. Приоритет имеет физический ввод пользователя."""

from __future__ import annotations

import configparser
import json
import os
import select
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import daemon_link as daemon
import screen
import xkb
from inputs import Inputs
from wayland import BTN_LEFT, BTN_MIDDLE, BTN_RIGHT, PRESSED, RELEASED, Way, WaylandError

HEATHER_HOME = Path(__file__).resolve().parents[2]      # heather/
MODULE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = MODULE_DIR / "config.json"
STATE_FILE = MODULE_DIR / "state" / "mine.json"
SHOT_DIR = HEATHER_HOME / "tmp" / "hands"
DESKTOP_DIRS = [Path.home() / ".local" / "share" / "applications",
                Path("/usr/local/share/applications"), Path("/usr/share/applications")]

DEFAULTS = {
    "yield_sec": 15,          # столько он должен не трогать ввод, чтобы она действовала
    "wait_sec": 60,           # столько она ждёт его паузы, потом отступает
    "key_delay_ms": 25,       # пауза между клавишами
    "shots_keep_hours": 2,    # сколько лежат её снимки экрана
}
BUTTONS = {"left": BTN_LEFT, "middle": BTN_MIDDLE, "right": BTN_RIGHT}
TEXT_MAX = 5000
LAUNCH_WAIT = 12.0
FOCUS_EVERY = 8                # при печати фокус сверяется каждые столько клавиш
AFTER_ACT = 5.0                # новое окно её приложения — «её» для справки, если появилось столько секунд


class HandsError(Exception):
    """Отказ с понятной для Хизер причиной."""


class NotStarted(HandsError):
    """The module refused before sending the gesture or launching the application."""


class Interrupted(HandsError):
    """Хозяин тронул ввод посреди действия (или фокус ушёл из её окна)."""


# ====================================================================== программы
@dataclass
class App:
    ident: str             # id desktop-файла: kadr, org.mozilla.firefox
    title: str             # Name
    exec: list[str]
    terminal: bool
    takes_arg: bool        # в Exec есть %u/%U/%f/%F — принимает адрес или файл


def _split_exec(line: str) -> tuple[list[str], bool]:
    """Exec из desktop-файла → команда без кодов полей (%u, %f…)."""
    takes = False
    out = []
    for tok in shlex.split(line):
        if len(tok) > 1 and tok.startswith("%") and set(tok[1:]) <= set("fFuUdDnNvmi"):
            takes = takes or bool(set(tok[1:]) & set("fFuU"))
            continue
        out.append(tok.replace("%%", "%"))
    return out, takes


def read_entry(path: Path) -> App | None:
    cp = configparser.RawConfigParser(strict=False)
    try:
        cp.read(path, encoding="utf-8")
        s = "Desktop Entry"
        if not cp.has_option(s, "Exec") or not cp.has_option(s, "Name"):
            return None
        if (cp.get(s, "Type", fallback="Application") != "Application"
                or cp.getboolean(s, "NoDisplay", fallback=False)
                or cp.getboolean(s, "Hidden", fallback=False)):
            return None
        args, takes = _split_exec(cp.get(s, "Exec"))
        return App(ident=path.stem, title=cp.get(s, "Name"), exec=args,
                   terminal=cp.getboolean(s, "Terminal", fallback=False), takes_arg=takes)
    except (configparser.Error, ValueError, OSError):
        return None


def find_app(name: str, dirs=None) -> App | None:
    """Программа по имени: id desktop-файла, её название или имя исполняемого файла."""
    want = str(name or "").strip().lower()
    dirs = DESKTOP_DIRS if dirs is None else dirs
    if not want or "/" in want or want.startswith("."):
        return None
    entries = []
    for d in dirs:
        try:
            files = sorted(d.glob("*.desktop"))
        except OSError:
            continue
        entries += [a for a in (read_entry(f) for f in files) if a is not None and a.exec]
    for key in (lambda a: a.ident.lower(), lambda a: a.title.lower(),
                lambda a: Path(a.exec[0]).name.lower()):
        for a in entries:
            if key(a) == want:
                return a
    return None


def _her_file(arg: str) -> bool:
    """Любой существующий файл или папка."""
    try:
        return Path(arg).expanduser().resolve().exists()
    except (OSError, RuntimeError, ValueError):
        return False


def _spawn(cmd: list[str]) -> None:
    subprocess.Popen(cmd, start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     cwd=str(HEATHER_HOME))


# ====================================================================== руки
class Hands:
    def __init__(self, way=None, inputs=None, asker=None, config_file: Path = CONFIG_FILE,
                 state_file: Path = STATE_FILE, shots: Path = SHOT_DIR, spawn=None,
                 clock=time.monotonic, wall=time.time):
        self.way = way if way is not None else Way()
        self.inputs = inputs if inputs is not None else Inputs()
        self.asker = asker if asker is not None else daemon
        self.config_file = Path(config_file)
        self.state_file = Path(state_file)
        self.shots = Path(shots)
        self.clock, self.wall = clock, wall
        self._spawn = spawn or _spawn
        self.cfg = self.load_config(self.config_file)
        self.mine: list[dict] = []        # её окна: identifier, app_id, title, geom, opened
        self._foreign: set[str] = set()   # идентификаторы окон, которые точно не её
        self.last_act = -1e9              # когда она действовала в последний раз
        self._booted = False
        self._loaded = False
        self._dirty = False
        self._accepting = False           # идёт hands_launch: новые окна — «её» для справки
        self._focus: tuple[str, str] | None = None    # (appid, title) окна в фокусе
        self._prev_mine: dict | None = None           # её окно, бывшее в фокусе до текущего
        self.touched = False              # хозяин тронул ввод с последней проверки
        self._last_shot: tuple[Path, tuple[int, int, int, int]] | None = None
        self._shots = 0

    # ------------------------------------------------------------------ настройки и состояние
    @staticmethod
    def load_config(path: Path) -> dict:
        cfg = dict(DEFAULTS)
        try:
            raw = json.loads(Path(path).read_text("utf-8"))
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, dict):
            for k in ("yield_sec", "wait_sec", "key_delay_ms", "shots_keep_hours"):
                v = raw.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                    cfg[k] = v
        cfg["yield_sec"] = min(float(cfg["yield_sec"]), 600.0)
        cfg["wait_sec"] = min(float(cfg["wait_sec"]), 900.0)
        return cfg

    def _load_state(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            raw = json.loads(self.state_file.read_text("utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for w in raw.get("windows") or []:
            if (isinstance(w, dict) and isinstance(w.get("identifier"), str)
                    and isinstance(w.get("app_id"), str)):
                self.mine.append({"identifier": w["identifier"], "app_id": w["app_id"],
                                  "title": str(w.get("title") or ""),
                                  "geom": list(w["geom"]) if isinstance(w.get("geom"), list)
                                  and len(w["geom"]) == 4 else None,
                                  "opened": float(w.get("opened") or 0)})

    def _save_state(self) -> None:
        if not self._dirty:
            return
        self._dirty = False
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"windows": self.mine}, ensure_ascii=False, indent=1),
                           "utf-8")
            os.replace(tmp, self.state_file)
        except OSError:
            pass

    # ------------------------------------------------------------------ связь и события
    def connect(self) -> None:
        self._load_state()
        if not self.way.alive:
            try:
                self.way.connect()
            except WaylandError as e:
                raise HandsError(f"не подключилась к Wayland: {e}") from None
            self._booted = False
        self.inputs.rescan()
        self._sync()

    def fds(self) -> list[int]:
        """Что ждать в паузе между вызовами: композитор и устройства ввода."""
        return ([self.way.fd] if self.way.fd >= 0 else []) + list(self.inputs.fds)

    def wait(self, sec: float) -> None:
        """Постоять в паузе, слушая композитор и ввод."""
        try:
            select.select(self.fds(), [], [], max(0.0, sec))
        except (OSError, ValueError):
            time.sleep(min(sec, 0.5))
        self.pump(0.01)

    def pump(self, timeout: float = 0.0) -> None:
        """Обработать события композитора и его ввод; сверить её окна.
        Ввод читается всегда, даже пока нет соединения с Wayland (сервер подключается к нему
        при первом инструменте). Раньше без соединения pump возвращался до чтения ввода: первое
        же движение хозяина оставляло устройство «готовым», select возвращался мгновенно, и
        сервер крутился вхолостую на целом ядре (1.0.1)."""
        way_ok = True
        try:
            self.way.pump(timeout)
        except WaylandError:
            way_ok = False             # в следующий раз подключится заново
        if self.inputs.poll(0):
            self.touched = True
        if way_ok:
            self._sync()

    def _pause(self, sec: float) -> None:
        """Подождать sec секунд, читая события композитора и его ввод."""
        end = self.clock() + sec
        while True:
            left = end - self.clock()
            if left <= 0:
                break
            self.pump(0)
            if self.inputs.poll(min(0.03, left)):
                self.touched = True
        self._sync()

    def _check(self) -> None:
        self.last_act = self.clock()           # она действует: окно, открывшееся сейчас, — её
        if self.touched:
            self.touched = False
            raise Interrupted("хозяин тронул мышь или клавиатуру — действие прервано. Посмотри на "
                              "экран (hands_look): окно могло измениться. Продолжай, только когда "
                              "он снова отойдёт.")

    def _entry_for(self, focus: tuple | None) -> dict | None:
        """Её окно с таким приложением и заголовком (без проверки близнецов)."""
        if focus is None:
            return None
        return next((e for e in self.mine
                     if e["app_id"] == focus[0] and e["title"] == focus[1]), None)

    def _sync(self) -> None:
        """Сверить её окна со списком окон композитора; запомнить новое; проследить фокус."""
        live = self.way.toplevels
        for e in list(self.mine):
            top = next((t for t in live if t.identifier == e["identifier"]), None)
            if top is None or (top.app_id and top.app_id != e["app_id"]):
                self.mine.remove(e)           # окно закрыли — или это уже другое приложение
                if top is not None:
                    self._foreign.add(e["identifier"])
                self._dirty = True
            elif top.title != e["title"]:
                e["title"] = top.title
                self._dirty = True
        m = self.way.active()
        cur = (m.appid, m.title) if m is not None and m.appid else None
        if cur != self._focus:
            # какое её окно было в фокусе до этой смены: новые окна его приложения, открывшиеся
            # сразу после её действия (диалог, «сохранить как»), — «её» для справки
            self._prev_mine = self._entry_for(self._focus)
            self._focus = cur
        known = {e["identifier"] for e in self.mine} | self._foreign
        if not self._booted:
            # первый раз после подключения: всё, что уже открыто и не записано в её окнах, — не её
            self._foreign |= {t.identifier for t in live if t.identifier and t.identifier not in known}
            self._booted = True
            self._save_state()
            return
        for t in live:
            if not t.identifier or t.identifier in known:
                continue
            known.add(t.identifier)
            if not t.app_id:                 # app_id придёт следующим событием
                continue
            prev = self._prev_mine
            hers = (self._accepting or (
                prev is not None and self.clock() - self.last_act <= AFTER_ACT
                and prev["app_id"] == t.app_id))
            if hers:
                self.mine.append({"identifier": t.identifier, "app_id": t.app_id, "title": t.title,
                                  "geom": None, "opened": self.wall()})
                self._dirty = True
            else:
                self._foreign.add(t.identifier)
        self._save_state()

    # ------------------------------------------------------------------ окна
    def focused_any(self, settle: float = 0.25) -> tuple[dict | None, str]:
        """Окно в фокусе (туда уйдут её клавиши) или (None, почему нельзя).
        Доступны все окна сеанса."""
        end = self.clock() + settle
        while True:
            m = self.way.active()
            if m is not None and m.appid:
                known = next((e for e in self.mine if e["app_id"] == m.appid
                              and e["title"] == m.title), None)
                hit = {"identifier": known["identifier"] if known else "",
                       "app_id": m.appid, "title": m.title,
                       "geom": list(m.geom) if m.geom else None, "opened": 0.0}
                if known is not None and hit["geom"] is not None and known["geom"] != hit["geom"]:
                    known["geom"] = hit["geom"]    # в фокусе геометрия верна
                    self._dirty = True
                return hit, ""
            if self.clock() >= end:
                return None, f"клавиатурный фокус не в окне (в фокусе: {self._focus_text()})"
            self._pause(0.03)

    def windows(self) -> dict:
        self.connect()
        self.pump(0.1)
        m = self.way.active()
        return {"monitors": self.way.snapshot(), "canvas": list(self.way.canvas()),
                "focus": m.public() if m is not None else None,
                "mine": [dict(e) for e in self.mine],
                "all": [t.public() | {"mine": self._entry_for((t.app_id, t.title)) is not None}
                        for t in self.way.toplevels]}

    def _window_line(self, e: dict, i: int) -> str:
        g = e.get("geom")
        where = f"[{g[0]},{g[1]} {g[2]}×{g[3]}]" if g else "[где оно на экране — пока неизвестно]"
        return f"{i}) {e['app_id']} — «{e['title'][:80]}» {where}"

    def _focus_text(self) -> str:
        return f"{self._focus[0]} — «{self._focus[1][:60]}»" if self._focus else "ничего"

    # ------------------------------------------------------------------ ворота
    def _gate(self) -> dict:
        try:
            g = self.asker.gate()
        except Exception as e:  # noqa: BLE001 — без ответа демона действовать нельзя
            raise HandsError(f"не действую: не узнала у демона, можно ли сейчас ({e}).") from None
        if g.get("locked"):
            raise HandsError("экран заблокирован: мышью и клавиатурой сейчас пользоваться нельзя.")
        if g.get("recording"):
            raise HandsError("идёт запись экрана: ничего не нажимаю и не печатаю, чтобы не попасть "
                             "в запись.")
        return g

    def _yield(self) -> None:
        """Дождаться, пока хозяин не тронет ввод yield_sec секунд подряд."""
        if not self.inputs.watching:
            raise HandsError("не вижу устройств ввода: не получится уступать хозяину — мышью и "
                             "клавиатурой не пользуюсь. Скажи хозяину.")
        need, wait = float(self.cfg["yield_sec"]), float(self.cfg["wait_sec"])
        end = self.clock() + wait
        while self.inputs.idle() < need:
            left = end - self.clock()
            if left <= 0:
                raise HandsError(f"хозяин за компьютером и трогает мышь или клавиатуру — ждала "
                                 f"{wait:.0f} с и не стала. Попробуй позже, когда он отойдёт (не "
                                 f"чаще раза в несколько минут), или скажи ему.")
            self._pause(min(0.2, left))

    def _ready(self) -> None:
        """Что должно быть верно перед действием: связь, экран не заблокирован, записи нет,
        хозяин отошёл от ввода."""
        try:
            self.connect()
            self._gate()
            self._yield()
        except HandsError as exc:
            raise NotStarted(str(exc)) from exc
        self.touched = False
        self.last_act = self.clock()

    # ------------------------------------------------------------------ запуск
    def launch(self, app_name: str, arg=None) -> str:
        self.connect()
        app = find_app(app_name)
        if app is None:
            raise NotStarted(f"не нашла программу «{app_name}». Нужна программа из меню "
                             f"приложений: имя запуска (kadr, google-chrome) "
                             f"или её название.")
        if any("firefox" in str(value).casefold() for value in (app.ident, *app.exec)):
            raise NotStarted("Firefox открывай через firefox(action=connect), там хозяин подтверждает запуск.")
        arg = str(arg).strip() if arg else ""
        if arg:
            if not (arg.startswith(("http://", "https://")) or _her_file(arg)):
                raise NotStarted("аргумент запуска — адрес в сети (https://…) или путь к "
                                 "существующему файлу.")
            if not app.takes_arg:
                raise NotStarted(f"«{app.title}» не принимает адрес или файл при запуске.")
        command = app.exec
        self._ready()
        before = {t.identifier for t in self.way.toplevels}
        known = {e["identifier"] for e in self.mine} | self._foreign
        self._accepting = True
        try:
            self._spawn(command + ([arg] if arg else []))
            end = self.clock() + LAUNCH_WAIT
            while self.clock() < end and not self._new(before, known):
                self._pause(0.1)
            self._pause(1.0)                 # окно встаёт, получает фокус и геометрию
            new = self._new(before, known)
        finally:
            self._accepting = False
        m = self.way.active()
        for e in self.mine:
            if e["identifier"] in {t.identifier for t in new} and m is not None \
                    and m.appid == e["app_id"] and m.title == e["title"]:
                e["geom"] = list(m.geom) if m.geom else None
        self._dirty = True
        self._save_state()
        opened = [e for e in self.mine if e["identifier"] in {t.identifier for t in new}]
        if not opened:
            return (f"Запустила «{app.title}», но нового окна не увидела: вероятно, программа "
                    f"открыла его в уже работающем окне. Что есть, покажет hands_windows.")
        lines = [f"Открыла «{app.title}»." + (f" Адрес/файл: {arg}." if arg else "")]
        lines += [self._window_line(e, i) for i, e in enumerate(opened, 1)]
        lines.append("Запомнила окно как «её» (справка в hands_status; нажимать можно в любом "
                     "окне, когда хозяин не трогает ввод). Сначала hands_look без аргументов — "
                     "увидеть окно.")
        return "\n".join(lines)

    def _new(self, before: set, known: set) -> list:
        return [t for t in self.way.toplevels
                if t.app_id and t.identifier not in known and t.identifier not in before]

    def forget(self) -> str:
        self.connect()
        n = len(self.mine)
        self.mine = []
        self._dirty = True
        self._save_state()
        return f"Забыла все окна, которые считала своими ({n}). Новые открой через hands_launch."

    # ------------------------------------------------------------------ смотреть
    def _region(self, monitor, region) -> tuple[tuple[int, int, int, int], str]:
        """Какую часть экрана снимать: (x, y, ширина, высота) и что это."""
        x0, y0, cw, ch = self.way.canvas()
        if region is not None:
            try:
                x, y, w, h = (int(v) for v in region)
            except (TypeError, ValueError):
                raise HandsError("region — четыре целых числа: x, y, ширина, высота.") from None
            if w < 16 or h < 16 or w > 5000 or h > 5000:
                raise HandsError("region: ширина и высота от 16 до 5000 пикселей.")
            x, y = max(x, x0), max(y, y0)
            w, h = min(w, x0 + cw - x), min(h, y0 + ch - y)
            if w < 16 or h < 16:
                raise HandsError("region целиком за краями экрана.")
            return (x, y, w, h), "указанная область"
        if monitor and str(monitor).lower() == "all":
            return (x0, y0, cw, ch), "весь экран"
        if monitor:
            mon = next((m for m in self.way.monitors.values() if m.name == monitor), None)
            if mon is None or not mon.width:
                names = ", ".join(m.name for m in self.way.monitors.values()) or "—"
                raise HandsError(f"монитора «{monitor}» нет. Есть: {names}; или all — весь экран.")
            return (mon.x, mon.y, mon.width, mon.height), f"монитор {mon.name}"
        e = self.focused_any(0.1)[0]
        if e is None or not e.get("geom"):
            e = next((e for e in self.mine if e.get("geom")), e)
        if e is not None and e.get("geom"):
            g = e["geom"]
            return tuple(g), f"окно в фокусе {e['app_id']} — «{e['title'][:60]}»"
        m = self.way.active() or next(iter(self.way.monitors.values()), None)
        if m is None or not m.width:
            raise HandsError("не знаю, что снимать: мониторы не ответили.")
        return (m.x, m.y, m.width, m.height), f"монитор {m.name}"

    def _shot(self, monitor, region) -> tuple[Path, tuple[int, int, int, int], str]:
        (x, y, w, h), what = self._region(monitor, region)
        self.shots.mkdir(parents=True, exist_ok=True)
        screen.cleanup(self.shots, self.cfg["shots_keep_hours"] * 3600, self.wall)
        self._shots += 1
        path = (self.shots / f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(self.wall()))}"
                            f"-{self._shots % 10000:04d}-{int(x)}x{int(y)}.jpg")
        try:
            iw, ih = screen.shot(path, (x, y, w, h))
        except screen.ScreenError as e:
            raise HandsError(f"снимок не получился: {e}") from None
        if (iw, ih) != (w, h):             # масштаб не 1:1 (бывает на экранах с дробным масштабом)
            what += f"; снимок {iw}×{ih} при области {w}×{h} — координаты умножай на {w / iw:.3f}"
        self._last_shot = (path, (x, y, w, h))
        return path, (x, y, w, h), what

    def look(self, monitor=None, region=None) -> str:
        self.connect()
        self.pump(0.1)
        path, (x, y, w, h), what = self._shot(monitor, region)
        try:
            g = self.asker.gate()
        except Exception:  # noqa: BLE001
            g = {}
        note = " На снимке заставка блокировки: экран заблокирован." if g.get("locked") else ""
        return (f"Снимок ({what}): {path}. Область экрана: от {x},{y}, размер {w}×{h}. "
                f"Координаты на снимке — те же, что на экране: пиксель снимка (px, py) — это "
                f"точка экрана ({x} + px, {y} + py). Посмотри его (Read).{note}")

    def find(self, text: str, monitor=None, region=None) -> str:
        self.connect()
        q = str(text or "").strip()
        if not q:
            raise HandsError("напиши, какое слово или надпись искать.")
        path, (x, y, _w, _h), what = self._shot(monitor, region)
        try:
            found = screen.find(screen.ocr(path), q, (x, y))
        except screen.ScreenError as e:
            raise HandsError(f"распознать текст не вышло: {e}") from None
        where = "точно" if found and all(f["exact"] for f in found) else "похоже"
        lines = [f"Искала «{q}» на снимке ({what}): {path}. Найдено {len(found)} ({where})."]
        lines += [f"  «{f['text']}» — центр {f['x']}, {f['y']}" for f in found]
        if not found:
            lines.append("Текст не распознан (мелкий, в картинке или иначе написан): посмотри "
                         "снимок сама и нажми по координатам.")
        else:
            lines.append("Нажать: hands_click с координатами центра.")
        return "\n".join(lines)

    # ------------------------------------------------------------------ действовать
    def _move_checked(self, x: int, y: int) -> dict:
        """Курсор в точку; под ним должно оказаться окно, иначе курсор возвращается."""
        m = self.way.active()
        prev = list(m.geom) if m is not None and m.geom else None
        frame = self.way.frames
        self._check()
        self.way.move(x, y)
        self._pause(0.08)
        self.way.wait_frame(frame, 0.25)     # композитор обработал движение: фокус под курсором
        hit, why = self.focused_any(0.3)
        if hit is None:
            if prev:                       # вернуть фокус туда, где он был
                self.way.move(prev[0] + prev[2] // 2, prev[1] + prev[3] // 2)
            raise HandsError(f"под точкой {x},{y} нет окна — не нажала. {why[0].upper()}{why[1:]}")
        return hit

    @staticmethod
    def _point(*values) -> tuple[int, ...]:
        try:
            return tuple(int(v) for v in values)
        except (TypeError, ValueError):
            raise HandsError("координаты — целые числа (из hands_look или hands_find).") from None

    def click(self, x, y, button: str = "left", count=1) -> str:
        x, y = self._point(x, y)
        if button not in BUTTONS:
            raise HandsError("button: left, right или middle.")
        count = self._point(count)[0]
        if not 1 <= count <= 3:
            raise HandsError("count — число щелчков, от 1 до 3 (2 — двойной).")
        self._ready()
        hit = self._move_checked(x, y)
        for i in range(count):
            self._check()
            self.way.button(BUTTONS[button], PRESSED)
            self._pause(0.04)
            self.way.button(BUTTONS[button], RELEASED)
            self._pause(0.08 if i + 1 < count else 0.25)
        return (f"Нажала ({button}{', ×' + str(count) if count > 1 else ''}) в {x}, {y} окна "
                f"{hit['app_id']} — «{hit['title'][:60]}». В фокусе: {self._focus_text()}.")

    def _need_focus(self) -> dict:
        hit, why = self.focused_any()
        if hit is None:
            raise HandsError(f"{why[0].upper()}{why[1:]}. Сначала нажми в окно (hands_click) "
                             f"или открой программу (hands_launch).")
        return hit

    def _same_window(self, a: dict, b: dict) -> bool:
        return (a["app_id"], a["title"]) == (b["app_id"], b["title"])

    def _combo(self, mods: list[str], sym: str) -> None:
        """Нажать клавишу sym с модификаторами (Shift, Control, Mod1, Mod4): своя раскладка на
        одну клавишу, модификаторы — напрямую."""
        km = xkb.build_keymap([sym])
        masks = xkb.mod_masks(km)
        self.way.set_keymap(km)
        mask = sum(masks.get(m, 0) for m in mods)
        try:
            if mask:
                self.way.modifiers(mask)
                self._pause(0.04)
            self.way.key(8, PRESSED)
            self._pause(0.05)
            self.way.key(8, RELEASED)
            self._pause(0.03)
        finally:
            self.way.modifiers(0)

    def type_(self, text) -> str:
        if not isinstance(text, str) or not text:
            raise HandsError("text — непустой текст.")
        if len(text) > TEXT_MAX:
            raise HandsError(f"текст длиннее {TEXT_MAX} знаков: раздели на части.")
        self.connect()
        try:
            symbols = [xkb.char_keysym(ch) for ch in text]
        except xkb.KeymapError as e:
            raise HandsError(str(e)) from None
        self._ready()
        hit = self._need_focus()
        self.way.set_keymap(xkb.build_keymap(symbols))
        codes = {sym: 8 + i for i, sym in enumerate(dict.fromkeys(symbols))}
        delay = float(self.cfg["key_delay_ms"]) / 1000.0
        done = 0
        try:
            for sym in symbols:
                if done % FOCUS_EVERY == FOCUS_EVERY - 1:
                    # фокус мог уйти (или в том же окне открылся диалог): туда не печатаем
                    still, why = self.focused_any(0.15)
                    if still is None:
                        raise Interrupted(f"{why[0].upper()}{why[1:]}.")
                    if not self._same_window(still, hit):
                        raise Interrupted(f"в фокусе теперь другое окно ({still['app_id']} — "
                                          f"«{still['title'][:60]}»): печать остановлена, посмотри "
                                          f"на него (hands_look).")
                self._check()
                self.way.key(codes[sym], PRESSED)
                self._pause(delay * 0.4)
                self.way.key(codes[sym], RELEASED)
                self._pause(delay * 0.6)
                done += 1
        except Interrupted as e:
            raise Interrupted(f"{e} Напечатано {done} из {len(symbols)} знаков — проверь поле "
                              f"(hands_find, hands_look): допечатай остальное или сотри.") from None
        return f"Напечатала {done} знаков в окно {hit['app_id']} — «{hit['title'][:60]}»."

    def key(self, keys) -> str:
        combos = [str(k).strip() for k in (keys if isinstance(keys, list) else str(keys).split(","))]
        combos = [c for c in combos if c]
        try:
            plan = [xkb.parse_combo(c) for c in combos]
        except xkb.KeymapError as e:
            raise HandsError(str(e)) from None
        if not plan:
            raise HandsError("keys — сочетание вроде «ctrl+s» или список: [\"ctrl+a\", \"delete\"].")
        self._ready()
        hit = self._need_focus()
        for mods, sym in plan:
            self._check()
            self._combo(mods, sym)
            self._pause(0.25)
        return (f"Нажала {', '.join(combos)} в окно {hit['app_id']} — «{hit['title'][:60]}». "
                f"В фокусе: {self._focus_text()}.")

    def scroll(self, x, y, clicks, horizontal: bool = False) -> str:
        x, y = self._point(x, y)
        clicks = self._point(clicks)[0]
        if clicks == 0 or abs(clicks) > 30:
            raise HandsError("clicks — число щелчков колеса от 1 до 30 (с минусом — вверх).")
        self._ready()
        hit = self._move_checked(x, y)
        for _ in range(abs(clicks)):
            self._check()
            self.way.scroll(1.0 if clicks > 0 else -1.0, horizontal)
            self._pause(0.06)
        return f"Прокрутила на {abs(clicks)} щелчков в {x}, {y} окна {hit['app_id']}."

    def drag(self, x1, y1, x2, y2, button: str = "left") -> str:
        x1, y1, x2, y2 = self._point(x1, y1, x2, y2)
        if button not in ("left", "right"):
            raise HandsError("button: left или right.")
        self._ready()
        hit = self._move_checked(x1, y1)
        steps = max(6, int((((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5) / 25))
        self.way.button(BUTTONS[button], PRESSED)
        try:
            self._pause(0.08)
            for i in range(1, steps + 1):
                self._check()
                self.way.move(x1 + (x2 - x1) * i / steps, y1 + (y2 - y1) * i / steps)
                self._pause(0.02)
            self._pause(0.08)
        finally:
            self.way.button(BUTTONS[button], RELEASED)   # кнопку не оставить нажатой
        self._pause(0.2)
        return f"Перетащила из {x1}, {y1} в {x2}, {y2} (кнопка {button}) в окне {hit['app_id']}."

    def close(self) -> str:
        self._ready()
        hit = self._need_focus()
        ident, title = hit["identifier"], hit["title"]

        def alive() -> bool:
            if ident:
                return any(t.identifier == ident for t in self.way.toplevels)
            return any(t.app_id == hit["app_id"] and t.title == title for t in self.way.toplevels)

        for mods, sym in ((["Mod1"], "F4"), (["Mod4", "Shift"], "c")):
            self._check()
            self._combo(mods, sym)
            end = self.clock() + 3
            while self.clock() < end and alive():
                self._pause(0.1)
            if not alive():
                self._sync()
                return f"Закрыла окно {hit['app_id']} — «{title[:60]}»."
        return (f"Окно {hit['app_id']} — «{title[:60]}» осталось открытым. "
                "Проверь, не показывает ли приложение диалог сохранения.")

    # ------------------------------------------------------------------ сводка
    def status(self) -> str:
        try:
            self.connect()
            self.pump(0.1)
        except HandsError as e:
            return f"Руки не работают: {e}"
        need = self.cfg["yield_sec"]
        if self.inputs.watching:
            idle = self.inputs.idle()
            who = (f"хозяин не трогал ввод {idle:.0f} с — действовать можно" if idle >= need
                   else f"хозяин за компьютером: не трогал ввод {idle:.0f} с из {need:g}")
        else:
            who = "устройств ввода не видно — мышью и клавиатурой пользоваться нельзя"
        try:
            g = self.asker.gate()
            state = ("экран заблокирован" if g.get("locked") else
                     "идёт запись экрана" if g.get("recording") else "экран не заблокирован, записи нет")
        except Exception:  # noqa: BLE001
            state = "демон не отвечает — сейчас действовать нельзя"
        out = [f"Руки: Wayland есть, устройств ввода {self.inputs.watching}; {who}; {state}. "
               f"Она уступает хозяину: ждёт {need:g} с без ввода (до {self.cfg['wait_sec']:g} с)."]
        if self.mine:
            out.append("Окна, открытые через hands_launch (справка; нажимать можно в любом окне):")
            out += ["  " + self._window_line(e, i) for i, e in enumerate(self.mine, 1)]
        else:
            out.append("Окон, открытых через hands_launch, нет; нажимать можно в любом окне.")
        out.append(f"В фокусе: {self._focus_text()}"
                   + (" — окно есть" if self.focused_any(0.05)[0] else " — окна нет"))
        out.append("Мониторы: " + ", ".join(f"{m.name} [{m.x},{m.y} {m.width}×{m.height}]"
                                              for m in sorted(self.way.monitors.values(),
                                                              key=lambda m: (m.x, m.y))) + ".")
        return "\n".join(out)
