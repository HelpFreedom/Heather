"""Снимок монитора для Хизер: grim → (поиск похожего на секреты) → сетка клеток → tmp/.

Правила:
  * только по явному вызову, не чаще раза в MIN_INTERVAL (10 с) — общий для всех процессов
    лимит (время последнего снимка — state/limit.json под flock); неудачный снимок лимит не тратит;
  * не снимать, пока идёт запись экрана (проверка до и после grim);
  * снимок живёт в tmp/ не дольше KEEP_SEC (2 минуты) и удаляется при следующем снимке;
  * похожее на пароли и ключи (по распознаванию tesseract) замазывается в сохранённой копии,
    Хизер получает предупреждение; распознанный текст никуда не пишется;
  * в сеть ничего не уходит.
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets as _secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path

from common import STATE_DIR, TMP_DIR, is_recording, secret_spans
from geometry import Grid, Monitor, Space, default_cell

MIN_INTERVAL = 10
KEEP_SEC = 120
MAX_SIDE = 2560           # снимок больше (4K и т. п.) уменьшается: Хизер всё равно видит его ужатым
FONT = "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf"
OCR_TIMEOUT = 40
REDACT_PAD = 4


# ---------------------------------------------------------------- уборка

def sweep(tmp_dir: Path, max_age: float = KEEP_SEC, now: float | None = None,
          keep: set | None = None) -> int:
    """Удалить снимки старше max_age (max_age=0 — все), кроме keep. Возвращает число удалённых."""
    now = time.time() if now is None else now
    keep = {str(p) for p in (keep or ())}
    n = 0
    try:
        files = [f for f in Path(tmp_dir).iterdir()
                 if f.name.startswith(("snap-", "raw-")) and f.suffix == ".png"]
    except OSError:
        return 0
    for f in files:
        if str(f) in keep:
            continue
        try:
            if max_age <= 0 or now - f.stat().st_mtime >= max_age:
                f.unlink()
                n += 1
        except OSError:
            pass
    return n


def _unlink(p) -> None:
    try:
        Path(p).unlink()
    except (FileNotFoundError, TypeError):
        pass
    except OSError:
        pass


# ---------------------------------------------------------------- картинка

def is_black(img) -> bool:
    """Почти чёрный кадр (так выглядит неудачный захват полноэкранной игры)."""
    small = img.convert("L").resize((96, 54))
    lo, hi = small.getextrema()
    hist = small.histogram()
    bright = sum(hist[24:])
    return hi < 24 or bright < 0.002 * 96 * 54


def parse_tsv(tsv: str) -> list[list[dict]]:
    """TSV tesseract → строки слов [{text, x, y, w, h}] в пикселях картинки."""
    lines: dict[tuple, list[dict]] = {}
    order: list[tuple] = []
    for i, row in enumerate(tsv.splitlines()):
        cols = row.split("\t")
        if i == 0 or len(cols) < 12 or cols[0] != "5":
            continue
        text = cols[11].strip()
        if not text:
            continue
        try:
            x, y, w, h = (int(v) for v in cols[6:10])
        except ValueError:
            continue
        key = tuple(cols[1:5])
        if key not in lines:
            lines[key] = []
            order.append(key)
        lines[key].append({"text": text, "x": x, "y": y, "w": w, "h": h})
    return [lines[k] for k in order]


def secret_boxes(lines: list[list[dict]]) -> list[tuple[int, int, int, int]]:
    """Рамки слов, попавших в похожие на секреты участки строки."""
    boxes = []
    for words in lines:
        text, pos = "", []
        for w in words:
            if text:
                text += " "
            pos.append((len(text), len(text) + len(w["text"])))
            text += w["text"]
        for a, b in secret_spans(text):
            for (s, e), w in zip(pos, words):
                if s < b and e > a:
                    boxes.append((w["x"], w["y"], w["w"], w["h"]))
    return boxes


def redact(img, boxes) -> None:
    from PIL import ImageDraw
    d = ImageDraw.Draw(img)
    for x, y, w, h in boxes:
        d.rectangle([x - REDACT_PAD, y - REDACT_PAD, x + w + REDACT_PAD, y + h + REDACT_PAD],
                    fill=(30, 30, 34))
        d.line([x - REDACT_PAD, y + h + REDACT_PAD, x + w + REDACT_PAD, y - REDACT_PAD],
               fill=(200, 60, 60), width=2)


def _font(size: int):
    from PIL import ImageFont
    try:
        return ImageFont.truetype(FONT, size)
    except OSError:
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()


def draw_grid(img, grid: Grid):
    """Тонкая двухцветная сетка (видна и на светлом, и на тёмном) и подписи клеток."""
    from PIL import Image, ImageDraw
    base = img.convert("RGBA")
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    W, H = base.size
    for c in range(1, grid.cols):
        x = c * grid.cell
        d.line([(x, 0), (x, H)], fill=(0, 0, 0, 110), width=1)
        d.line([(x + 1, 0), (x + 1, H)], fill=(255, 255, 255, 110), width=1)
    for r in range(1, grid.rows):
        y = r * grid.cell
        d.line([(0, y), (W, y)], fill=(0, 0, 0, 110), width=1)
        d.line([(0, y + 1), (W, y + 1)], fill=(255, 255, 255, 110), width=1)
    size = max(10, min(22, grid.cell // 6))
    font = _font(size)
    for c in range(grid.cols):
        for r in range(grid.rows):
            x, y, w, h = grid.rect(c, r)
            if w < size * 1.5 or h < size:
                continue
            name = grid.name(c, r)
            bx = d.textbbox((0, 0), name, font=font)
            tw, th = bx[2] - bx[0], bx[3] - bx[1]
            d.rectangle([x + 2, y + 2, x + 2 + tw + 6, y + 2 + th + 6], fill=(0, 0, 0, 120))
            d.text((x + 5 - bx[0], y + 5 - bx[1]), name, font=font, fill=(255, 255, 140, 235),
                   stroke_width=1, stroke_fill=(0, 0, 0, 200))
    return Image.alpha_composite(base, layer).convert("RGB")


# ---------------------------------------------------------------- лимит частоты

class RateLimit:
    def __init__(self, path: Path, interval: float = MIN_INTERVAL, clock=time.time):
        self.path = Path(path)
        self.interval = max(MIN_INTERVAL, interval)       # ниже 10 с не опустить
        self.clock = clock

    def _locked(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        f = open(self.path.with_name(self.path.name + ".lock"), "a")
        fcntl.flock(f, fcntl.LOCK_EX)
        return f

    def _read(self) -> float | None:
        try:
            v = json.loads(self.path.read_text("utf-8")).get("last")
            return float(v) if v is not None else None
        except (OSError, ValueError, TypeError, AttributeError):
            return None

    def _write(self, v: float | None) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"last": v}), "utf-8")
        os.replace(tmp, self.path)

    def reserve(self) -> tuple[bool, float | None, float]:
        """(можно?, прежнее значение — для отката, сколько ждать)."""
        with self._locked():
            last, now = self._read(), self.clock()
            if last is not None:
                if last > now:                 # часы ушли назад — отсчёт заново
                    last = now
                left = last + self.interval - now
                if left > 0:
                    self._write(last)
                    return False, last, left
            self._write(now)
            return True, last, 0.0

    def rollback(self, prev: float | None) -> None:
        with self._locked():
            self._write(prev)


# ---------------------------------------------------------------- снимок

class Snapshotter:
    def __init__(self, tmp_dir: Path = TMP_DIR, state_dir: Path = STATE_DIR,
                 run=subprocess.run, which=shutil.which, clock=time.time,
                 recording=is_recording, toplevels=None, keep_sec: float = KEEP_SEC,
                 timers: bool = True):
        self.tmp_dir = Path(tmp_dir)
        self.state_dir = Path(state_dir)
        self.meta_file = self.state_dir / "last.json"
        self.limit = RateLimit(self.state_dir / "limit.json", clock=clock)
        self.run = run
        self.which = which
        self.clock = clock
        self.recording = recording
        self.toplevels = toplevels          # () -> [{"identifier", "app_id", "title"}]
        self.keep_sec = keep_sec
        self.timers = timers
        self.own: set[str] = set()          # снимки этого процесса — удалить при выходе
        self._langs: str | None = None
        self._lock = threading.Lock()

    # --- служебное ---
    def _grim(self, args: list[str], out: Path) -> str:
        """'' — получилось, иначе текст ошибки."""
        try:
            r = self.run(["nice", "-n", "19", "grim", "-l", "1", *args, str(out)],
                         capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as e:
            return str(e)[:200]
        if r.returncode != 0 or not out.exists():
            return ((r.stderr or "").strip()[:200]) or "grim не создал файл"
        return ""

    def _ocr_langs(self) -> str:
        if self._langs is None:
            langs = "eng"
            try:
                r = self.run(["tesseract", "--list-langs"], capture_output=True, text=True,
                             timeout=15)
                have = set((r.stdout or "").split())
                langs = "+".join(x for x in ("eng", "rus") if x in have) or "eng"
            except (OSError, subprocess.SubprocessError):
                pass
            self._langs = langs
        return self._langs

    def find_secrets(self, png: Path) -> tuple[list | None, str]:
        """(рамки секретов или None, если проверить не удалось; пояснение)."""
        if not self.which("tesseract"):
            return None, "tesseract не установлен"
        env = dict(os.environ, OMP_THREAD_LIMIT="1")
        try:
            r = self.run(["nice", "-n", "19", "tesseract", str(png), "stdout", "-l",
                          self._ocr_langs(), "--psm", "11", "tsv"],
                         capture_output=True, text=True, timeout=OCR_TIMEOUT, env=env)
        except subprocess.TimeoutExpired:
            return None, f"распознавание не уложилось в {OCR_TIMEOUT} с"
        except (OSError, subprocess.SubprocessError) as e:
            return None, str(e)[:120]
        if r.returncode != 0:
            return None, (r.stderr or "").strip()[:120] or "tesseract завершился с ошибкой"
        return secret_boxes(parse_tsv(r.stdout or "")), ""

    def _schedule_delete(self, path: Path) -> None:
        if not self.timers:
            return
        t = threading.Timer(self.keep_sec, self._expire, args=(path,))
        t.daemon = True
        t.start()

    def _expire(self, path: Path) -> None:
        _unlink(path)
        with self._lock:
            self.own.discard(str(path))

    def cleanup(self) -> None:
        """При выходе процесса: удалить свои снимки и всё просроченное."""
        with self._lock:
            own, self.own = list(self.own), set()
        for p in own:
            _unlink(p)
        sweep(self.tmp_dir, self.keep_sec, now=self.clock())

    def wait_left(self) -> float:
        last = self.limit._read()
        if last is None:
            return 0.0
        now = self.clock()
        return max(0.0, min(last, now) + self.limit.interval - now)

    def load_meta(self) -> dict | None:
        try:
            m = json.loads(self.meta_file.read_text("utf-8"))
            return m if isinstance(m, dict) else None
        except (OSError, ValueError):
            return None

    def _save_meta(self, meta: dict) -> None:
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self.meta_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False), "utf-8")
        os.replace(tmp, self.meta_file)

    # --- главное ---
    def take(self, monitor: Monitor, grid: bool = True, cell: int | None = None) -> dict:
        """{"ok": bool, "text": str для Хизер, "path": str|None, "meta": dict|None}."""
        from PIL import Image

        now = self.clock()
        sweep(self.tmp_dir, self.keep_sec, now=now)
        if self.recording():
            return {"ok": False, "text": "Идёт запись экрана — снимок не делаю.", "path": None}
        if not self.which("grim"):
            return {"ok": False, "text": "Нет grim — снимок сделать нечем.", "path": None}
        ok, prev, left = self.limit.reserve()
        if not ok:
            return {"ok": False, "path": None,
                    "text": f"Снимать можно не чаще раза в {int(self.limit.interval)} с. "
                            f"Подожди ещё {max(1, int(left + 0.999))} с."}
        self.tmp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        raw = self.tmp_dir / f"raw-{_secrets.token_hex(6)}.png"
        out: Path | None = None
        notes: list[str] = []
        try:
            err = self._grim(["-o", monitor.name], raw)
            if err:
                self.limit.rollback(prev)        # снимка не было — лимит не тратим
                return {"ok": False, "path": None, "text": f"Снимок не получился: {err}."}
            os.chmod(raw, 0o600)
            if self.recording():
                return {"ok": False, "path": None,
                        "text": "Началась запись экрана — снимок удалён, не смотрю."}
            with Image.open(raw) as im:
                img = im.convert("RGB")
            source = "монитор"
            if is_black(img):
                alt = self._try_window(monitor, raw)
                if alt is not None:
                    img, source = alt, "окно"
                    notes.append("Снимок монитора вышел чёрным; снято само полноэкранное окно "
                                 f"({monitor.appid or 'игра'}) через захват окна — совпадает с "
                                 "экраном, раз окно на весь монитор.")
                else:
                    notes.append("Снимок почти чёрный: либо на экране темно, либо игра выводит "
                                 "картинку мимо композитора (direct scanout / Vulkan) и захват её "
                                 "не видит. Указывать на нём точно не выйдет — спроси хозяина "
                                 "словами или попроси оконный режим.")

            # похожее на секреты — по полноразмерному кадру
            boxes, why = self.find_secrets(raw if source == "монитор" else self._save_tmp(img, raw))
            # уменьшить слишком большой снимок
            factor = 1.0
            if max(img.size) > MAX_SIDE:
                factor = MAX_SIDE / max(img.size)
                img = img.resize((round(img.width * factor), round(img.height * factor)),
                                 Image.LANCZOS)
            space = Space(monitor, img.width, img.height,
                          int(cell) if cell else default_cell(img.width, img.height))
            g = space.grid
            if boxes:
                scaled = [(round(x * factor), round(y * factor), round(w * factor),
                           round(h * factor)) for x, y, w, h in boxes]
                redact(img, scaled)
                cells = sorted({g.cell_at(x + w / 2, y + h / 2) for x, y, w, h in scaled},
                               key=lambda c: (len(c), c))[:8]
                notes.append(f"⚠ На экране видны строки, похожие на пароль, ключ или токен "
                             f"({len(boxes)} шт., клетки {', '.join(cells)}). В сохранённой "
                             f"копии они замазаны; не пытайся их прочесть и не пересказывай. "
                             f"Скажи хозяину, что секрет открыт на экране.")
            elif boxes is None:
                notes.append(f"Проверить снимок на пароли и ключи не удалось ({why}) — "
                             f"если увидишь что-то похожее, не пересказывай.")
            if grid:
                img = draw_grid(img, g)
            if self.recording():
                return {"ok": False, "path": None,
                        "text": "Началась запись экрана — снимок удалён, не смотрю."}
            out = self.tmp_dir / f"snap-{_secrets.token_hex(6)}.png"
            fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                img.save(f, "PNG", compress_level=3)
        except Exception as e:  # noqa: BLE001 — битая картинка, нет места и т. п.
            if out is not None:
                _unlink(out)                     # недописанный снимок не оставлять
            return {"ok": False, "path": None, "text": f"Снимок не получился: {str(e)[:200]}."}
        finally:
            _unlink(raw)
            _unlink(raw.with_name(raw.stem + "-w.png"))

        # прежние снимки (в т. ч. других процессов) — удалить: не копим
        sweep(self.tmp_dir, 0, keep={out})
        with self._lock:
            self.own = {str(out)}
        self._schedule_delete(out)
        mon = dict(monitor.to_dict(), appid="", title="")   # заголовки окон на диск не пишем
        meta = {"monitor": mon, "img_w": img.width, "img_h": img.height,
                "cell": g.cell, "cols": g.cols, "rows": g.rows, "grid": bool(grid),
                "time": now, "path": str(out), "source": source}
        self._save_meta(meta)
        text = self.describe(meta, notes)
        return {"ok": True, "text": text, "path": str(out), "meta": meta}

    def _save_tmp(self, img, raw: Path) -> Path:
        p = raw.with_name(raw.stem + "-w.png")
        img.save(p, "PNG", compress_level=1)
        return p

    def _try_window(self, monitor: Monitor, raw: Path):
        """Монитор вышел чёрным: если на нём полноэкранное окно — снять само окно (grim -T)."""
        if not monitor.fullscreen or self.toplevels is None:
            return None
        from PIL import Image

        from wayland_info import find_toplevel
        try:
            ident = find_toplevel(self.toplevels(), monitor.appid, monitor.title)
        except Exception:
            ident = None
        if not ident:
            return None
        alt = raw.with_name(raw.stem + "-w.png")
        if self._grim(["-T", ident], alt):
            _unlink(alt)
            return None
        try:
            with Image.open(alt) as im:
                img = im.convert("RGB")
        except OSError:
            return None
        finally:
            _unlink(alt)
        return None if is_black(img) else img

    @staticmethod
    def describe(meta: dict, notes: list[str]) -> str:
        m = meta["monitor"]
        w, h = meta["img_w"], meta["img_h"]
        lines = [f"Снимок монитора {m['name']}: {meta['path']}",
                 f"Размер {w}×{h} пикселей; монитор {m['width']}×{m['height']} логических точек "
                 f"(масштаб {m.get('scale', 1):g})."]
        g = Grid(w, h, meta["cell"])
        if meta.get("grid"):
            lines.append(f"Сетка: клетки {g.cell}×{g.cell} пикселей, столбцы A–{g.last().rstrip('0123456789')} "
                         f"слева направо, строки 1–{g.rows} сверху вниз (A1 — левый верхний угол, "
                         f"подпись клетки — в её левом верхнем углу).")
        else:
            lines.append(f"Сетка не нарисована, но клетки работают так же: {g.cell}×{g.cell} "
                         f"пикселей, от A1 до {g.last()}.")
        lines.append("Посмотри снимок через Read. Для point указывай пиксели этого снимка [x, y] "
                     "или клетки «C4» (центр клетки), «C4:E6» (прямоугольник).")
        lines.append(f"Снимок удалится через {KEEP_SEC // 60} мин или при следующем снимке.")
        return "\n".join(lines + notes)
