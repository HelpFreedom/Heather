"""Проверка изображений и их установка в качестве фона."""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

MODULE = "wallpaper-keeper"
HERE = Path(__file__).resolve().parent

# Смены самого модуля — они в лимитах. "random" — только старые записи версии 1.0.0 (инструмента
# больше нет): они честно считаются в лимитах, но откат на них не идёт.
CHANGE_KINDS = ("set", "revert", "random")
OWN_KINDS = ("set", "revert")                     # откат возвращает только эти записи
LIB_NAME_RE = re.compile(r"^\d{8}-\d{4}-[a-z0-9-]{1,48}\.(png|jpg|webp)$")
TEMP_PREFIX, TEMP_SUFFIX = ".wk-", ".part"        # .part не подходит под find в wallpaper.sh
EXT = {"png": "png", "jpeg": "jpg", "webp": "webp"}
SECRET_ENV_RE = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|COOKIE", re.I)
PNG_SIG = b"\x89PNG\r\n\x1a\n"
HISTORY_MAX = 3000
PENDING_STALE_SEC = 600
LOG_MAX = 256 * 1024

DEFAULTS: dict = {
    "max_per_day": 3,             # смен модуля в календарные сутки
    "max_per_24h": 3,             # и за скользящие 24 часа
    "min_interval_hours": 2.0,    # между сменами модуля
    "quiet_start": "00:00",       # тихие часы: смена только с force
    "quiet_end": "07:00",
    "owner_defer_hours": 3.0,     # хозяин сам сменил обои — автосмена ждёт
    "due_hours": 20.0,            # столько без смены — «пора»
    "due_event_gap_hours": 6.0,   # событие «пора» не чаще
    "active_input_hours": 2.0,    # «рабочий день идёт»: ввод за последние N часов
    "script_timeout_sec": 90,
    "max_file_mb": 30,
    "min_width": 1280,
    "min_height": 720,
    "min_ratio": 1.3,
    "max_ratio": 2.4,
    "min_stddev": 0.02,           # меньше — «почти однотонная» (0..1, по уменьшенной копии)
    "upscale": True,
    "upscale_width": 2560,
    "keep_days": 30,
    "max_files": 200,
    "max_gb": 1.5,
    "poll_sec": 60,
}


class WallError(Exception):
    """Понятная Хизер ошибка или отказ (текст уходит ей как есть)."""


# ====================================================================== пути
@dataclass
class Paths:
    state: Path
    heather: Path
    lib: Path
    script: Path
    awww: str = "awww"
    magick: str = "magick"

    @classmethod
    def default(cls) -> "Paths":
        home = Path.home()
        return cls(state=HERE / "state", heather=HERE.parent.parent,
                   lib=home / "pix" / "wall" / "heather",
                   script=home / ".config" / "dwl" / "wallpaper.sh")

    def roots(self) -> list[Path]:
        return [self.heather / "tmp" / "gen", self.heather / "media"]


def _real(p) -> str:
    return os.path.realpath(str(p))


def _under(path: str, root) -> bool:
    root = _real(root)
    return path == root or path.startswith(root.rstrip("/") + "/")


# ====================================================================== окружение и запуск
def session_env(base: dict | None = None, uid: int | None = None) -> dict:
    """Окружение для awww и wallpaper.sh: без секретов, с сеансом Wayland. Сеанса нет — WallError."""
    base = dict(os.environ if base is None else base)
    uid = os.getuid() if uid is None else uid
    env = {k: v for k, v in base.items() if not SECRET_ENV_RE.search(k)}
    run_dir = env.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
    if not os.path.isdir(run_dir):
        raise WallError(f"нет XDG_RUNTIME_DIR ({run_dir}): сеанс Wayland не найден, обои не ставлю")
    wd = env.get("WAYLAND_DISPLAY") or ""
    if not wd:
        try:
            socks = sorted(n for n in os.listdir(run_dir)
                           if re.fullmatch(r"wayland-\d+", n)
                           and stat.S_ISSOCK(os.stat(os.path.join(run_dir, n)).st_mode))
        except OSError:
            socks = []
        wd = "wayland-0" if "wayland-0" in socks else (socks[0] if socks else "")
    sock = wd if wd.startswith("/") else os.path.join(run_dir, wd)
    try:
        ok = bool(wd) and stat.S_ISSOCK(os.stat(sock).st_mode)
    except OSError:
        ok = False
    if not ok:
        raise WallError("нет сеанса Wayland (WAYLAND_DISPLAY): awww и wallpaper.sh не запускаю")
    env["XDG_RUNTIME_DIR"], env["WAYLAND_DISPLAY"] = run_dir, wd
    home = env.get("HOME") or str(Path.home())
    env["HOME"] = home
    if not env.get("DBUS_SESSION_BUS_ADDRESS") and os.path.exists(os.path.join(run_dir, "bus")):
        env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=" + os.path.join(run_dir, "bus")
    parts = [p for p in env.get("PATH", "").split(":") if p]
    for extra in (os.path.join(home, ".local", "bin"), "/usr/local/bin", "/usr/bin", "/bin"):
        if extra not in parts:              # wal лежит в ~/.local/bin — без него скрипт падает
            parts.append(extra)
    env["PATH"] = ":".join(parts)
    return env


def run(argv: list[str], env: dict, timeout: float, nice: bool = True) -> tuple[int, str, str]:
    """Запуск без shell. По тайм-ауту убивается вся группа процессов. → (код, stdout, stderr).
    Код 124 — тайм-аут, 127 — программы нет."""
    cmd = (["nice", "-n", "19"] if nice else []) + [str(a) for a in argv]
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=env, start_new_session=True)
    except OSError as e:
        return 127, "", f"не запустилась: {e.strerror or e}"
    try:
        out, err = p.communicate(timeout=timeout)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        out, err = p.communicate()
        rc = 124
        err = (err or b"") + f"\nтайм-аут {timeout:.0f} с".encode()
    return rc, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def tail(text: str, n: int = 600) -> str:
    text = text.strip()
    return text if len(text) <= n else "…" + text[-n:]


# ====================================================================== awww query
QUERY_RE = re.compile(r"([^\s:]+): \d+x\d+,.*?currently displaying: (?:image: (.+?)|(color.*?))\s*$")


def parse_query(text: str) -> dict[str, str | None]:
    """Вывод → {монитор: путь картинки или None (сплошной цвет)}."""
    res: dict[str, str | None] = {}
    for line in text.splitlines():
        m = QUERY_RE.search(line)
        if m:
            res[m.group(1)] = m.group(2) if m.group(2) else None
    return res


def main_path(displayed: dict) -> str | None:
    """Что на экране «в целом»: картинка, которая показана на большинстве мониторов."""
    imgs = [p for p in displayed.values() if p]
    if not imgs:
        return None
    return Counter(_real(p) for p in imgs).most_common(1)[0][0]


def all_show(displayed: dict, path) -> bool:
    return bool(displayed) and all(p and _real(p) == _real(path) for p in displayed.values())


# ====================================================================== запись экрана
RECORDERS = {"wf-recorder", "wl-screenrec", "gpu-screen-recorder"}


def is_recording(runtime_dir: str | None = None, proc: str = "/proc") -> bool:
    """Super+R: pid-файл $XDG_RUNTIME_DIR/screenrec.pid или процесс записи (как в других модулях)."""
    runtime_dir = runtime_dir or os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    try:
        pid = Path(runtime_dir, "screenrec.pid").read_text().split()[0]
        if pid.isdigit() and Path(proc, pid, "comm").read_text().strip() in RECORDERS:
            return True
    except (OSError, IndexError):
        pass
    try:
        entries = os.listdir(proc)
    except OSError:
        return False
    for e in entries:
        if e.isdigit():
            try:
                if Path(proc, e, "comm").read_text().strip() in RECORDERS:
                    return True
            except OSError:
                continue
    return False


# ====================================================================== картинка
def sniff(data: bytes) -> str:
    """Настоящий тип по заголовку: png, jpeg, webp. Анимацию и GIF — отказ."""
    if data[:6] in (b"GIF87a", b"GIF89a"):
        raise WallError("это GIF — обоями ставлю только неподвижные png, jpeg, webp")
    if data[:8] == PNG_SIG:
        pos = 8
        while pos + 8 <= len(data):
            size = int.from_bytes(data[pos:pos + 4], "big")
            kind = data[pos + 4:pos + 8]
            if kind == b"acTL":
                raise WallError("это анимированный PNG — нужна неподвижная картинка")
            if kind in (b"IDAT", b"IEND"):
                break
            pos += 12 + size
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if len(data) >= 16 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        if (data[12:16] == b"VP8X" and len(data) > 20 and data[20] & 0x02) or b"ANMF" in data[:65536]:
            raise WallError("это анимированный WebP — нужна неподвижная картинка")
        return "webp"
    raise WallError("по заголовку это не png, jpeg или webp")


TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n",
                     "o", "p", "r", "s", "t", "u", "f", "h", "ts", "ch", "sh", "sch", "", "y", "",
                     "e", "yu", "ya"]))


def slug(text: str, limit: int = 40) -> str:
    s = "".join(TRANSLIT.get(c, c) for c in (text or "").lower())
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    if len(s) > limit:
        s = s[:limit].rsplit("-", 1)[0] if "-" in s[:limit] else s[:limit]
    return s.strip("-") or "wall"


def clean_text(s, limit: int) -> str:
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(s or "")).strip()
    return s[:limit]


def clean_tags(tags) -> list[str]:
    if tags is None:
        return []
    if isinstance(tags, str):
        tags = re.split(r"[,;]", tags)
    if not isinstance(tags, list):
        raise WallError("tags — список коротких строк")
    out = []
    for t in tags[:12]:
        t = clean_text(t, 40)
        if t and t not in out:
            out.append(t)
    return out


# ====================================================================== состояние
def _write_json(path: Path, data) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def fresh_state() -> dict:
    return {"version": 1, "seq": 0, "expected": None, "baseline_at": None,
            "owner_changed_at": None, "last_due_event": None, "last_cleanup": None, "entries": []}


class Store:
    def __init__(self, state_dir: Path):
        self.dir = Path(state_dir)
        self._last_log = ("", 0.0)

    def ensure(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)

    def log(self, msg: str) -> None:
        last, at = self._last_log
        if msg == last and time.monotonic() - at < 3600:     # сторож не повторяет одно и то же
            return
        self._last_log = (msg, time.monotonic())
        try:
            self.ensure()
            p = self.dir / "log.txt"
            if p.exists() and p.stat().st_size > LOG_MAX:
                os.replace(p, self.dir / "log.txt.1")
            with open(p, "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {clean_text(msg, 800)}\n")
        except OSError:
            pass

    @contextmanager
    def lock(self, wait: float = 0.0):
        """Одна операция за раз. Не дождались — WallError."""
        self.ensure()
        fd = os.open(self.dir / "op.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise WallError("уже идёт другая операция с обоями — попробуй через минуту")
                    time.sleep(0.2)
            yield
        finally:
            os.close(fd)

    def config(self) -> dict:
        """config.json с миграцией: недостающие ключи дописываются, неверные значения — по умолчанию."""
        self.ensure()
        p = self.dir / "config.json"
        raw: dict = {}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raw = {}
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            self.log("config.json не читается — беру значения по умолчанию")
            return dict(DEFAULTS)
        cfg = {}
        for k, dv in DEFAULTS.items():
            v = raw.get(k, dv)
            if isinstance(dv, bool):
                ok = isinstance(v, bool)
            elif isinstance(dv, (int, float)):
                ok = isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0
            else:
                ok = isinstance(v, str) and bool(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v))
            cfg[k] = v if ok else dv
        if any(k not in raw for k in DEFAULTS):
            try:
                _write_json(p, {**raw, **{k: cfg[k] for k in DEFAULTS if k not in raw}})
            except OSError as e:
                self.log(f"config.json не записался: {e}")
        return cfg

    def load(self) -> dict:
        p = self.dir / "history.json"
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return fresh_state()
        except (OSError, ValueError):
            bad = p.with_name(f"history.json.bad-{int(time.time())}")
            try:
                os.replace(p, bad)
            except OSError:
                pass
            self.log(f"history.json испорчен — отложен в {bad.name}, начинаю заново")
            return fresh_state()
        st = fresh_state()
        if isinstance(data, dict):
            st.update({k: data[k] for k in st if k in data})
        if not isinstance(st["entries"], list):
            st["entries"] = []
        st["entries"] = [e for e in st["entries"] if isinstance(e, dict)]
        st["version"] = 1
        return st

    def save(self, st: dict) -> None:
        self.ensure()
        _write_json(self.dir / "history.json", st)


# ====================================================================== время и лимиты
def _hm(s: str) -> tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def quiet_release(t: float, cfg: dict) -> float | None:
    """Если t в тихих часах — когда они кончатся; иначе None."""
    (sh, sm), (eh, em) = _hm(cfg["quiet_start"]), _hm(cfg["quiet_end"])
    start, end = sh * 60 + sm, eh * 60 + em
    if start == end:
        return None
    dt = datetime.fromtimestamp(t)
    now = dt.hour * 60 + dt.minute
    day = dt.replace(hour=eh, minute=em, second=0, microsecond=0)
    if start < end:
        return day.timestamp() if start <= now < end else None
    if now >= start:
        return (day + timedelta(days=1)).timestamp()
    if now < end:
        return day.timestamp()
    return None


def change_times(st: dict) -> list[float]:
    return sorted(float(e["t"]) for e in st["entries"]
                  if e.get("kind") in CHANGE_KINDS and e.get("result") == "ok"
                  and isinstance(e.get("t"), (int, float)))


def blockers(st: dict, cfg: dict, t: float, force: bool) -> list[tuple[float, str]]:
    """Что мешает смене в момент t: [(когда перестанет мешать, причина)]."""
    out = []
    times = change_times(st)
    if not force:
        q = quiet_release(t, cfg)
        if q:
            out.append((q, f"тихие часы {cfg['quiet_start']}–{cfg['quiet_end']}"))
        if times:
            r = times[-1] + cfg["min_interval_hours"] * 3600
            if t < r:
                out.append((r, f"с прошлой смены меньше {cfg['min_interval_hours']:g} ч"))
        oc = st.get("owner_changed_at")
        if isinstance(oc, (int, float)):
            r = oc + cfg["owner_defer_hours"] * 3600
            if t < r:
                out.append((r, f"хозяин сам менял обои в {fmt_t(oc)} — жду "
                               f"{cfg['owner_defer_hours']:g} ч"))
    day = datetime.fromtimestamp(t).date()
    if sum(1 for x in times if datetime.fromtimestamp(x).date() == day) >= cfg["max_per_day"]:
        nxt = datetime.combine(day + timedelta(days=1), datetime.min.time()).timestamp()
        out.append((nxt, f"сегодня уже {int(cfg['max_per_day'])} смены (лимит суток)"))
    window = [x for x in times if t - 86400 < x <= t]
    lim = int(cfg["max_per_24h"])
    if len(window) >= lim:
        r = window[len(window) - lim] + 86400 if lim > 0 else t + 86400
        out.append((r, f"за последние 24 ч уже {len(window)} смены (лимит {lim})"))
    return out


def next_allowed(st: dict, cfg: dict, now: float, force: bool = False) -> tuple[float, list[str]]:
    """→ (самое раннее время смены, причины, по которым сейчас нельзя)."""
    t, reasons = now, []
    for i in range(30):
        b = blockers(st, cfg, t, force)
        if not b:
            return t, reasons
        if i == 0:
            reasons = [r for _, r in b]
        t = max(r for r, _ in b) + (1 if max(r for r, _ in b) <= t else 0)
    return t, reasons


def last_any_change(st: dict) -> float | None:
    ts = [float(e["t"]) for e in st["entries"] if isinstance(e.get("t"), (int, float))
          and ((e.get("kind") in CHANGE_KINDS and e.get("result") == "ok") or e.get("kind") == "owner")]
    if isinstance(st.get("baseline_at"), (int, float)):
        ts.append(float(st["baseline_at"]))
    return max(ts) if ts else None


def is_due(st: dict, cfg: dict, now: float) -> bool:
    """Пора менять: за due_hours не было смен (ни моих, ни хозяина) и сейчас не тихие часы.
    Пока сторож ни разу не видел экран (нет ни истории, ни снимка) — не пора."""
    if quiet_release(now, cfg):
        return False
    last = last_any_change(st)
    return last is not None and now - last >= cfg["due_hours"] * 3600


def fmt_t(t: float | None, now: float | None = None) -> str:
    if not isinstance(t, (int, float)):
        return "—"
    dt = datetime.fromtimestamp(t)
    if now is not None and datetime.fromtimestamp(now).date() == dt.date():
        return dt.strftime("%H:%M")
    return dt.strftime("%H:%M %d.%m")


# ====================================================================== хранитель
class Keeper:
    def __init__(self, paths: Paths | None = None, clock=time.time, recording=is_recording,
                 env_fn=session_env, sleep=time.sleep, verify_wait: float = 6.0):
        self.paths = paths or Paths.default()
        self.store = Store(self.paths.state)
        self.clock = clock
        self.recording = recording
        self.env_fn = env_fn
        self.sleep = sleep
        self.verify_wait = verify_wait

    # ---------------------------------------------------------------- мелочи
    def log(self, msg: str) -> None:
        self.store.log(msg)

    def query(self, env: dict) -> dict:
        rc, out, err = run([self.paths.awww, "query"], env, timeout=10, nice=False)
        if rc != 0:
            raise WallError(f"awww query не ответил (код {rc}): {tail(err or out, 200)}")
        disp = parse_query(out)
        if not disp:
            raise WallError("awww query не показал ни одного монитора")
        return disp

    def query_safe(self, env: dict) -> dict:
        try:
            return self.query(env)
        except WallError as e:
            self.log(str(e))
            return {}

    def _new_entry(self, st: dict, kind: str, **kw) -> dict:
        st["seq"] = int(st.get("seq") or 0) + 1
        now = self.clock()
        e = {"id": st["seq"], "t": now, "time": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
             "kind": kind, **kw}
        st["entries"].append(e)
        self._trim(st)
        return e

    def _trim(self, st: dict) -> None:
        ents = st["entries"]
        if len(ents) <= HISTORY_MAX:
            return
        extra = len(ents) - HISTORY_MAX
        gone = [e for e in ents[:-50] if not (e.get("path") and os.path.exists(e["path"]))]
        drop = {id(e) for e in gone[:extra]}
        ents = [e for e in ents if id(e) not in drop]
        st["entries"] = ents[-HISTORY_MAX:]

    def created(self, st: dict) -> set[str]:
        """Файлы библиотеки, которые создал модуль (по истории)."""
        return {_real(e["path"]) for e in st["entries"]
                if e.get("kind") == "set" and isinstance(e.get("path"), str)
                and self.in_lib(e["path"])}

    def in_lib(self, path: str) -> bool:
        p = _real(path)
        return os.path.dirname(p) == _real(self.paths.lib) and bool(LIB_NAME_RE.match(os.path.basename(p)))

    def rating_of(self, st: dict, path: str) -> str | None:
        rp = _real(path)
        for e in reversed(st["entries"]):
            if e.get("rating") and isinstance(e.get("path"), str) and _real(e["path"]) == rp:
                return e["rating"]
        return None

    def check_allowed(self, st: dict, cfg: dict, force: bool) -> None:
        if self.recording():
            raise WallError("идёт запись экрана — обои не меняю; можно сразу после конца записи")
        now = self.clock()
        t, reasons = next_allowed(st, cfg, now, force)
        if t > now:
            hint = ""
            if not force and any(r.startswith(("тихие", "хозяин", "с прошлой")) for r in reasons):
                hint = " (force=true — только если хозяин прямо попросил сменить сейчас)"
            raise WallError(f"сейчас не меняю: {'; '.join(reasons)}. Можно с {fmt_t(t, now)}{hint}")

    def resolve_source(self, path: str) -> Path:
        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            raise WallError("path — путь к картинке в heather/tmp/gen/ или heather/media/")
        p = Path(path.strip()).expanduser()
        if not p.is_absolute():
            p = self.paths.heather / p
        rp = _real(p)
        if not any(_under(rp, r) for r in self.paths.roots()):
            raise WallError("беру картинки только из heather/tmp/gen/ и heather/media/")
        try:
            st = os.stat(rp)
        except OSError:
            raise WallError(f"файла нет: {p.name}") from None
        if not stat.S_ISREG(st.st_mode):
            raise WallError(f"это не обычный файл: {p.name}")
        return Path(rp)

    def sidecar(self, src: Path, seed=None) -> dict:
        info: dict = {"file": src.name}
        meta = src.with_suffix(".json")
        try:
            if meta.is_file() and meta.stat().st_size <= 65536:
                d = json.loads(meta.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    for k in ("seed", "model"):
                        if isinstance(d.get(k), (int, str)) and not isinstance(d.get(k), bool):
                            info[k] = d[k] if isinstance(d[k], int) else clean_text(d[k], 80)
        except (OSError, ValueError):
            pass
        if isinstance(seed, int) and not isinstance(seed, bool):
            info["seed"] = seed
        return info

    def _temp(self) -> Path:
        return self.paths.lib / f"{TEMP_PREFIX}{secrets.token_hex(6)}{TEMP_SUFFIX}"

    def _unique(self, fmt: str, why: str) -> Path:
        stamp = datetime.fromtimestamp(self.clock()).strftime("%Y%m%d-%H%M")
        base = slug(why)
        for i in range(1, 100):
            name = f"{stamp}-{base}{'' if i == 1 else f'-{i}'}.{EXT[fmt]}"
            p = self.paths.lib / name
            if not os.path.lexists(p):
                return p
        raise WallError("не нашла свободного имени в библиотеке")

    def _prepare_lib(self) -> None:
        lib = self.paths.lib
        if os.path.islink(lib):
            raise WallError("~/pix/wall/heather — символическая ссылка; туда не пишу")
        lib.mkdir(parents=True, exist_ok=True)

    def inspect(self, tmp: Path, fmt: str, cfg: dict, env: dict) -> dict:
        """magick: размеры, целостность, однотонность. Плохо — WallError."""
        spec = f"{fmt.upper()}:{tmp}"
        rc, out, err = run([self.paths.magick, "identify", "-format", "%w %h\\n", spec], env, 60)
        lines = [ln for ln in out.split("\n") if ln.strip()]
        if rc != 0 or err.strip() or not lines:
            raise WallError(f"картинка битая или не читается (magick identify): {tail(err or out, 200)}")
        if len(lines) > 1:
            raise WallError("в файле несколько кадров (анимация) — нужна неподвижная картинка")
        try:
            w, h = (int(x) for x in lines[0].split()[:2])
        except ValueError:
            raise WallError(f"magick identify ответил непонятно: {tail(out, 100)}") from None
        if w < cfg["min_width"] or h < cfg["min_height"]:
            raise WallError(f"картинка {w}×{h} — мала, нужно хотя бы "
                            f"{cfg['min_width']}×{cfg['min_height']}")
        ratio = w / h if h else 0
        if not cfg["min_ratio"] <= ratio <= cfg["max_ratio"]:
            raise WallError(f"соотношение сторон {ratio:.2f} ({w}×{h}) — нужно от "
                            f"{cfg['min_ratio']:g} до {cfg['max_ratio']:g}, для обоев рисуй 16:9")
        rc, out, err = run([self.paths.magick, spec, "-resize", "512x512>", "-format",
                            "%[fx:standard_deviation]", "info:"], env, 60)
        if rc != 0 or err.strip():
            raise WallError(f"картинка битая (не декодируется целиком): {tail(err or out, 200)}")
        try:
            sd = float(out.strip().split()[0])
        except (ValueError, IndexError):
            raise WallError(f"magick не посчитал разброс цветов: {tail(out, 100)}") from None
        if sd < cfg["min_stddev"]:
            raise WallError(f"картинка почти однотонная (разброс {sd:.3f} < {cfg['min_stddev']:g}) — "
                            "pywal не возьмёт из неё палитру; нарисуй другую")
        return {"width": w, "height": h, "stddev": round(sd, 4)}

    def maybe_upscale(self, tmp: Path, fmt: str, info: dict, cfg: dict, env: dict,
                      steps: list) -> tuple[Path, dict | None]:
        if not cfg["upscale"] or info["width"] >= cfg["upscale_width"]:
            return tmp, None
        out = self._temp()
        width = int(cfg["upscale_width"])
        argv = [self.paths.magick, f"{fmt.upper()}:{tmp}", "-filter", "Lanczos", "-resize", f"{width}x",
                "-unsharp", "0x0.8+0.5+0.02"]
        if fmt in ("jpeg", "webp"):
            argv += ["-quality", "92"]
        argv.append(f"{fmt.upper()}:{out}")
        rc, _o, err = run(argv, env, 120)
        try:
            if rc != 0 or not out.exists() or out.stat().st_size == 0:
                raise OSError(tail(err, 200) or f"код {rc}")
            rc2, o2, e2 = run([self.paths.magick, "identify", "-format", "%w %h\\n",
                               f"{fmt.upper()}:{out}"], env, 60)
            w, h = (int(x) for x in o2.split()[:2])
            if rc2 != 0 or e2.strip() or w != width:
                raise OSError(f"увеличенная копия не та: {tail(e2 or o2, 100)}")
        except (OSError, ValueError) as e:
            steps.append(f"увеличение до {width} не вышло ({e}) — ставлю оригинал")
            self.log(f"upscale не вышел: {e}")
            out.unlink(missing_ok=True)
            return tmp, None
        steps.append(f"увеличена {info['width']}×{info['height']} → {w}×{h} (Lanczos)")
        return out, {"width": w, "height": h}

    # ---------------------------------------------------------------- установка
    def own_file(self, st: dict, path, created: set[str] | None = None) -> bool:
        """Файл модуля: в библиотеке, имя по шаблону, создан модулем (запись set), обычный файл.
        created — заранее посчитанный self.created(st), чтобы не пересчитывать в цикле."""
        if not isinstance(path, str) or not path or "\x00" in path:
            return False
        rp = _real(path)
        if created is None:
            created = self.created(st)
        return (self.in_lib(rp) and rp in created and not os.path.islink(path)
                and os.path.isfile(rp) and not os.path.islink(rp))

    def _own_target(self, st: dict, path) -> str:
        """ЕДИНСТВЕННАЯ проверка пути перед wallpaper.sh и `awww img`. Аргумент обязателен:
        без файла скрипт выбрал бы случайные обои хозяина — этого модуль не делает никогда.
        Годится только файл библиотеки ~/pix/wall/heather/, созданный самим модулем (принятый
        через wallpaper_set). Иначе WallError, и ничего не запускается."""
        if not isinstance(path, str) or not path.strip():
            raise WallError("отказ: wallpaper.sh без файла не запускаю — случайных обоев модуль не ставит")
        if not os.path.isabs(path):
            raise WallError("отказ: путь к обоям должен быть абсолютным")
        if not self.own_file(st, path):
            raise WallError(f"отказ: {os.path.basename(path)} — не обои модуля из ~/pix/wall/heather/ "
                            "(ставлю только то, что нарисовала Хизер и приняла через wallpaper_set)")
        return _real(path)

    def _script(self, env: dict, cfg: dict, st: dict, arg: str) -> tuple[int, str]:
        target = self._own_target(st, arg)          # до запуска; без файла — исключение
        rc, out, err = run([str(self.paths.script), target], env, float(cfg["script_timeout_sec"]))
        return rc, tail((out + "\n" + err).strip(), 600)

    def _awww_img(self, env: dict, st: dict, path: str) -> int:
        target = self._own_target(st, path)
        rc, _o, _err = run([self.paths.awww, "img", target, "--transition-type", "grow",
                            "--transition-pos", "center", "--transition-duration", "1"], env, 30)
        return rc

    def _verify(self, env: dict, want: str) -> dict:
        """Ждёт до verify_wait с, пока все мониторы покажут want."""
        deadline = time.monotonic() + self.verify_wait
        while True:
            disp = self.query_safe(env)
            if all_show(disp, want) or time.monotonic() >= deadline:
                return disp
            self.sleep(0.5)

    def _check_script(self) -> None:
        s = self.paths.script
        if not (os.path.isfile(s) and os.access(s, os.X_OK)):
            raise WallError(f"нет исполняемого скрипта {s} — ставить обои нечем")

    def _rollback(self, env: dict, cfg: dict, st: dict, prev: str | None,
                  steps: list) -> tuple[dict, bool]:
        """Вернуть прежние обои — только если это обои модуля из истории. → (экран, пробовала ли).
        Хозяйские прежние не ставятся (правило хозяина), случайные — тем более: тогда экран
        остаётся как есть, а Хизер получает ошибку."""
        if not prev:
            steps.append("откат: прежних обоев модуля нет (первая смена или экран не читался) — "
                         "ничего не ставлю, оставляю как есть")
            return self.query_safe(env), False
        if not self.own_file(st, prev):
            steps.append(f"откат: прежние обои ({os.path.basename(prev)}) не из библиотеки модуля "
                         "или их файла уже нет — их не ставлю, оставляю как есть")
            return self.query_safe(env), False
        try:
            rc = self._awww_img(env, st, prev)
            steps.append(f"откат: awww img прежних — код {rc}")
            rc, _out = self._script(env, cfg, st, prev)
            steps.append(f"откат: wallpaper.sh с прежними — код {rc}")
        except WallError as e:                       # не должно случиться: own_file уже проверен
            steps.append(f"откат: {e}")
            return self.query_safe(env), False
        disp = self._verify(env, prev)
        steps.append("откат: прежние обои на экране" if all_show(disp, prev)
                     else "откат: на экране не прежние обои — проверь")
        return disp, True

    def _apply(self, st: dict, cfg: dict, env: dict, entry: dict, target: str,
               steps: list, prev: str | None, own_file: bool) -> dict:
        """Запуск wallpaper.sh с target, проверка экрана, при неудаче откат. entry уже в st (pending)."""
        try:
            rc, out = self._script(env, cfg, st, target)
        except WallError as e:                       # привратник отказал — скрипт не запускался
            entry.update(result="failed", error=str(e), steps=steps + [str(e)])
            self.store.save(st)
            self.log(f"{entry['kind']} отказ: {e}")
            raise
        steps.append(f"wallpaper.sh — код {rc}")
        entry["script_rc"] = rc
        if out:
            entry["script_tail"] = tail(out, 300)
        disp = self._verify(env, target) if rc == 0 else self.query_safe(env)
        shown = main_path(disp)
        if rc == 0 and all_show(disp, target):
            steps.append(f"на всех мониторах ({', '.join(sorted(disp))}) — {os.path.basename(target)}")
            entry.update(result="ok", file=os.path.basename(target), steps=steps)
            st["expected"] = shown
            self.store.save(st)
            self.log(f"{entry['kind']} ok: {entry['file']}")
            return entry
        # чужие обои на экране — только если знаем, что было до смены и это не оно
        foreign = bool(prev) and bool(shown) and _real(shown) not in (_real(target), _real(prev))
        tried = False
        if foreign:
            steps.append(f"на экране чужие обои ({os.path.basename(shown)}) — похоже, хозяин сменил "
                         "их в это же время; не откатываю")
            disp_after = disp
        else:
            disp_after, tried = self._rollback(env, cfg, st, prev, steps)
        entry.update(result="failed", steps=steps,
                     error=f"wallpaper.sh код {rc}" if rc else "на экране не те обои")
        still_shown = any(p and _real(p) == _real(target) for p in disp_after.values())
        if own_file and self.in_lib(target) and not still_shown:
            try:
                os.unlink(target)
                entry["removed"] = True
                steps.append("неудачный файл убран из библиотеки")
            except OSError:
                pass
        st["expected"] = main_path(disp_after) or st.get("expected")
        self.store.save(st)
        self.log(f"{entry['kind']} failed: rc={rc} {tail(out, 200)}")
        if foreign:
            head = "обои не поставились: хозяин, похоже, сменил их сам в это время."
        elif tried and all_show(disp_after, prev):
            head = "обои не поставились, вернула прежние."
        elif tried:
            head = "обои не поставились, и прежние вернуть не вышло — проверь экран (wallpaper_status)."
        elif not still_shown:
            head = ("обои не поставились; на экране остались прежние. Других обоев не ставила: "
                    "откат идёт только на мои прежние обои из истории, а их здесь нет.")
        else:
            head = ("обои не поставились; новые видны не на всех мониторах. Других обоев не ставила "
                    "(откат только на мои прежние, а их здесь нет) — проверь экран (wallpaper_status).")
        raise WallError(head + "\nШаги: " + "; ".join(steps)
                        + (f"\nВывод скрипта: {tail(out, 400)}" if out else ""))

    # ---------------------------------------------------------------- операции
    def set(self, path: str, why: str, tags=None, force: bool = False, seed=None) -> dict:
        why = clean_text(why, 300)
        if not why:
            raise WallError("why обязателен: коротко, почему эти обои (контекст)")
        tags = clean_tags(tags)
        src = self.resolve_source(path)
        env = self.env_fn()
        self._check_script()
        with self.store.lock():
            cfg = self.store.config()
            st = self.store.load()
            self.check_allowed(st, cfg, bool(force))
            max_bytes = int(cfg["max_file_mb"] * 1024 * 1024)
            fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                size = os.fstat(fd).st_size
                if size > max_bytes:
                    raise WallError(f"файл {size / 1048576:.1f} МБ — больше {cfg['max_file_mb']} МБ")
                with os.fdopen(os.dup(fd), "rb") as f:
                    data = f.read(max_bytes + 1)
            finally:
                os.close(fd)
            if len(data) > max_bytes:
                raise WallError(f"файл больше {cfg['max_file_mb']} МБ")
            fmt = sniff(data)
            steps = [f"проверен: {fmt}, {len(data) / 1048576:.1f} МБ"]
            self._prepare_lib()
            tmp = self._temp()
            temps = [tmp]
            try:
                with open(tmp, "xb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                info = self.inspect(tmp, fmt, cfg, env)
                steps.append(f"{info['width']}×{info['height']}, разброс цветов {info['stddev']}")
                final_tmp, up = self.maybe_upscale(tmp, fmt, info, cfg, env, steps)
                temps.append(final_tmp)
                final = self._unique(fmt, why)
                os.rename(final_tmp, final)
                dfd = os.open(self.paths.lib, os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            finally:
                for t in temps:
                    if t.exists():
                        t.unlink(missing_ok=True)
            steps.append(f"в библиотеке: {final.name}")
            prev = main_path(self.query_safe(env))
            entry = self._new_entry(st, "set", path=str(final), file=final.name, why=why, tags=tags,
                                    source=self.sidecar(src, seed), size=[info["width"], info["height"]],
                                    upscaled=up and [up["width"], up["height"]], forced=bool(force),
                                    prev=prev and os.path.basename(prev), result="pending")
            self.store.save(st)
            e = self._apply(st, cfg, env, entry, str(final), steps, prev, own_file=True)
            self._cleanup_locked(st, cfg, env)
            return e

    def revert_candidates(self, st: dict, current: str | None) -> list[str]:
        """Прежние обои модуля, новые первыми: только записи set/revert с результатом ok,
        файл создан модулем и лежит в библиотеке, без dislike, не текущий. Смены хозяина
        (owner), старые random и чужие файлы не попадают сюда никогда."""
        cands, seen = [], {_real(current)} if current else set()
        created = self.created(st)
        for e in reversed(st["entries"]):
            p = e.get("path")
            if e.get("kind") not in OWN_KINDS or e.get("result") != "ok" or not isinstance(p, str):
                continue
            rp = _real(p)
            if rp in seen:
                continue
            seen.add(rp)
            if self.own_file(st, p, created) and self.rating_of(st, rp) != "dislike":
                cands.append(rp)
        return cands

    def revert(self, n: int = 1, force: bool = False, why: str = "") -> dict:
        try:
            n = int(n)
        except (TypeError, ValueError):
            raise WallError("n — целое число от 1") from None
        if n < 1 or n > 50:
            raise WallError("n — от 1 до 50")
        env = self.env_fn()
        self._check_script()
        with self.store.lock():
            cfg = self.store.config()
            st = self.store.load()
            prev = main_path(self.query_safe(env)) or st.get("expected")
            cands = self.revert_candidates(st, prev)
            if not cands:
                raise WallError(
                    "откатывать не на что: в истории нет моих прежних обоев, файл которых ещё лежит в "
                    "~/pix/wall/heather/ (их не было, их убрала чистка или dislike). Обои хозяина и "
                    "случайные не ставлю; новые — только через wallpaper_set.")
            if len(cands) < n:
                raise WallError(f"в истории только {len(cands)} моих прежних обоев из библиотеки — "
                                f"на {n} назад вернуться нельзя")
            target = cands[n - 1]
            self.check_allowed(st, cfg, bool(force))
            entry = self._new_entry(st, "revert", path=target, file=os.path.basename(target),
                                    why=clean_text(why, 300) or f"откат на {n} назад", tags=[],
                                    forced=bool(force), prev=prev and os.path.basename(prev),
                                    result="pending")
            self.store.save(st)
            return self._apply(st, cfg, env, entry, target, [f"возвращаю {os.path.basename(target)}"],
                               prev, own_file=False)

    def rate(self, rating: str, note: str = "") -> dict:
        if rating not in ("like", "dislike"):
            raise WallError("rating — like или dislike")
        with self.store.lock(wait=5):
            st = self.store.load()
            try:
                cur = main_path(self.query(self.env_fn()))
            except WallError as e:
                cur = st.get("expected")
                self.log(f"rate: {e}")
            if not cur:
                raise WallError("не знаю, какие обои сейчас на экране")
            rp = _real(cur)
            entry = next((e for e in reversed(st["entries"])
                          if isinstance(e.get("path"), str) and _real(e["path"]) == rp), None)
            if entry is None:
                entry = self._new_entry(st, "observed", path=rp, file=os.path.basename(rp),
                                        result="observed", why="оценка обоев, которых нет в истории")
            entry.update(rating=rating, rating_note=clean_text(note, 300), rated_at=self.clock())
            removed = False
            if rating == "dislike" and rp in self.created(st) and os.path.isfile(rp):
                try:
                    os.unlink(rp)
                    removed = True
                    entry["removed"] = True
                except OSError as e:
                    self.log(f"dislike: не удалила {os.path.basename(rp)}: {e}")
            self.store.save(st)
            self.log(f"rate {rating}: {os.path.basename(rp)}")
            return {"file": os.path.basename(rp), "rating": rating, "removed": removed,
                    "module_file": rp in self.created(st), "entry": entry.get("id")}

    # ---------------------------------------------------------------- сторож
    def observe(self) -> dict | None:
        """Раз в минуту: что на экране. Чужая смена — запись «хозяин сменил». Занято — None."""
        try:
            env = self.env_fn()
        except WallError:
            return None
        try:
            with self.store.lock():
                disp = self.query_safe(env)
                cur = main_path(disp)
                if not cur:
                    return None
                st = self.store.load()
                now = self.clock()
                changed = False
                for e in st["entries"]:      # «pending» без хозяина (процесс оборвался)
                    if e.get("result") == "pending" and now - float(e.get("t", now)) > PENDING_STALE_SEC \
                            and not (isinstance(e.get("path"), str) and _real(e["path"]) == cur):
                        e["result"], e["error"] = "failed", "операция прервалась"
                        changed = True
                exp = st.get("expected")
                if exp is None:
                    st["expected"], st["baseline_at"] = cur, now
                    self.store.save(st)
                    return {"baseline": os.path.basename(cur)}
                if all_show(disp, exp):
                    if changed:
                        self.store.save(st)
                    return None
                pend = next((e for e in reversed(st["entries"]) if e.get("result") == "pending"
                             and isinstance(e.get("path"), str) and _real(e["path"]) == cur), None)
                if pend is not None:
                    pend.update(result="ok", note="подтвердил сторож (операция оборвалась после смены)")
                    st["expected"] = cur
                    self.store.save(st)
                    return {"confirmed": os.path.basename(cur)}
                if _real(exp) == cur:          # разные картинки на мониторах, главная — та же
                    if changed:
                        self.store.save(st)
                    return None
                e = self._new_entry(st, "owner", path=cur, file=os.path.basename(cur),
                                    result="observed", in_library=self.in_lib(cur),
                                    module_file=cur in self.created(st),
                                    outputs={k: v and os.path.basename(v) for k, v in disp.items()})
                st["expected"], st["owner_changed_at"] = cur, now
                self.store.save(st)
                self.log(f"хозяин сменил обои: {e['file']}")
                return {"owner": e["file"]}
        except WallError:
            return None

    def cleanup(self) -> list[str]:
        try:
            with self.store.lock():
                st = self.store.load()
                cfg = self.store.config()
                try:
                    env = self.env_fn()
                except WallError:
                    env = None
                return self._cleanup_locked(st, cfg, env)
        except WallError:
            return []

    def _cleanup_locked(self, st: dict, cfg: dict, env: dict | None) -> list[str]:
        lib = self.paths.lib
        now = self.clock()
        st["last_cleanup"] = now
        if not lib.is_dir() or lib.is_symlink():
            self.store.save(st)
            return []
        files: dict[str, os.stat_result] = {}
        removed: list[str] = []
        with os.scandir(lib) as it:
            for de in it:
                try:
                    s = de.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(s.st_mode):
                    continue
                if de.name.startswith(TEMP_PREFIX) and de.name.endswith(TEMP_SUFFIX):
                    if now - s.st_mtime > 3600:          # брошенный временный файл модуля
                        Path(de.path).unlink(missing_ok=True)
                    continue
                files[_real(de.path)] = s
        created = self.created(st)
        born = {}
        for e in st["entries"]:
            if e.get("kind") == "set" and isinstance(e.get("path"), str):
                born.setdefault(_real(e["path"]), float(e.get("t", 0)))
        keep = {_real(e["path"]) for e in st["entries"][-5:] if isinstance(e.get("path"), str)}
        if st.get("expected"):
            keep.add(_real(st["expected"]))
        if env is not None:
            keep |= {_real(p) for p in self.query_safe(env).values() if p}
        eligible = sorted((p for p in files if p in created and p not in keep
                           and self.rating_of(st, p) != "like" and self.in_lib(p)),
                          key=lambda p: born.get(p, files[p].st_mtime))

        def drop(p: str) -> None:
            if not self.in_lib(p):            # второй замок: только наши имена в нашей папке
                return
            try:
                os.unlink(p)
            except OSError:
                return
            removed.append(os.path.basename(p))
            files.pop(p, None)
            for e in st["entries"]:
                if isinstance(e.get("path"), str) and _real(e["path"]) == p:
                    e["cleaned_at"] = now

        for p in list(eligible):
            if now - born.get(p, files[p].st_mtime) > cfg["keep_days"] * 86400:
                drop(p)
        rest = [p for p in eligible if p in files]
        max_bytes = cfg["max_gb"] * 1024 ** 3
        while rest and (len(files) > cfg["max_files"] or sum(s.st_size for s in files.values()) > max_bytes):
            drop(rest.pop(0))
        if removed:
            self.log(f"чистка библиотеки: убрано {len(removed)}: {', '.join(removed[:10])}")
        self.store.save(st)
        return removed

    # ---------------------------------------------------------------- чтение
    def status(self) -> dict:
        st = self.store.load()
        cfg = self.store.config()
        now = self.clock()
        disp: dict = {}
        err = None
        try:
            disp = self.query(self.env_fn())
        except WallError as e:
            err = str(e)
        times = change_times(st)
        day = datetime.fromtimestamp(now).date()
        t, reasons = next_allowed(st, cfg, now, False)
        last = next((e for e in reversed(st["entries"]) if e.get("kind") in CHANGE_KINDS
                     and e.get("result") == "ok"), None)
        recording = self.recording()
        return {
            "now_on_screen": {k: v and os.path.basename(v) for k, v in disp.items()} or None,
            "screen_error": err,
            "current_path": main_path(disp) or st.get("expected"),
            "last_change": last and {"time": fmt_t(last["t"], now), "file": last.get("file"),
                                     "kind": last.get("kind")},
            "owner_changed_at": fmt_t(st.get("owner_changed_at"), now) if st.get("owner_changed_at") else None,
            "changes_today": sum(1 for x in times if datetime.fromtimestamp(x).date() == day),
            "changes_24h": sum(1 for x in times if now - 86400 < x <= now),
            "limits": {"per_day": cfg["max_per_day"], "per_24h": cfg["max_per_24h"],
                       "min_interval_hours": cfg["min_interval_hours"],
                       "quiet": f"{cfg['quiet_start']}–{cfg['quiet_end']}"},
            "can_change_now": t <= now and not recording,
            "next_allowed": "сейчас" if t <= now else fmt_t(t, now),
            "blocked_by": reasons + (["идёт запись экрана"] if recording else []),
            "due": is_due(st, cfg, now),
            "recent": [brief(e, now) for e in st["entries"][-5:]][::-1],
        }

    def listing(self, n: int = 20) -> list[dict]:
        try:
            n = max(1, min(int(n), 200))
        except (TypeError, ValueError):
            n = 20
        st = self.store.load()
        now = self.clock()
        return [brief(e, now) for e in st["entries"][-n:]][::-1]


def brief(e: dict, now: float) -> dict:
    out = {"id": e.get("id"), "time": fmt_t(e.get("t"), now), "kind": e.get("kind"),
           "file": e.get("file"), "result": e.get("result")}
    for k in ("why", "tags", "rating", "rating_note", "error", "source", "removed", "cleaned_at"):
        if e.get(k):
            out[k] = e[k] if k != "cleaned_at" else fmt_t(e[k], now)
    return out
