"""Загрузка внешних модулей и управление их процессами.

Модуль — папка heather/modules/<имя>/ с manifest.json, README.md, тестами и кодом.
Может давать:
  sensor — долгоживущий процесс-датчик: шлёт события демону через сокет;
           в stdin получает команды JSON-строками (например {"op": "fan_action", "id": …});
  tools  — MCP-сервер с инструментами для неё (подключается к её разговору);
  fan    — кнопки в веере (нужно право ui): [{"id", "title", "svg"}].

Состояние (включён, заявленные при подключении права) — state/modules.json.
"""

from __future__ import annotations

import asyncio
import fcntl
from contextlib import contextmanager
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path

from . import tool_contracts

from . import config

log = logging.getLogger("heather.modules")

ALL_PERMS = {"read_files", "read_system", "network", "exec", "write_files", "notify",
             "microphone", "camera", "screen", "ui", "autostart", "input"}
SAFE_PERMS = {"read_files", "read_system", "notify"}
PERM_TITLES = {
    "read_files": "читать файлы", "read_system": "читать состояние системы",
    "network": "ходить в сеть", "exec": "запускать программы", "write_files": "писать файлы",
    "notify": "присылать уведомления", "microphone": "слушать микрофон", "camera": "камера",
    "input": "управлять мышью и клавиатурой",
    "screen": "видеть экран", "ui": "кнопки в веере", "autostart": "автозапуск",
}
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
STATE_FILE = config.STATE / "modules.json"


def perms_text(perms) -> str:
    return ", ".join(str(PERM_TITLES.get(p, p)) for p in perms) or "только своё"


def load_state(*, strict=False) -> dict:
    try:
        data = json.loads(STATE_FILE.read_text("utf-8"))
        if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
            raise ValueError("Неверный формат реестра модулей")
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}


@contextmanager
def registry():
    """Serialize registration, user switches and automatic sensor shutdown across processes."""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with STATE_FILE.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield load_state(strict=True)


def set_enabled(name: str, enabled: bool) -> bool:
    with registry() as state:
        if name not in state:
            return False
        state[name]["enabled"] = enabled
        save_state(state)
        return True


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(STATE_FILE)


def read_manifest(path: Path) -> dict:
    m = json.loads((path / "manifest.json").read_text("utf-8"))
    if not isinstance(m, dict):
        raise ValueError("manifest.json — не объект")
    return m


def validate_manifest(m: dict, name: str, approved: set[str]) -> list[str]:
    errs = []
    if m.get("name") != name:
        errs.append(f"name в манифесте должен быть «{name}»")
    errs.extend(tool_contracts.errors(m))
    perms = m.get("permissions")
    if not isinstance(perms, list) or not all(isinstance(p, str) for p in perms):
        errs.append("permissions — список строк")
        perms = []
    unknown = set(perms) - ALL_PERMS
    if unknown:
        errs.append(f"неизвестные права: {', '.join(sorted(unknown))}")
    extra = set(perms) - approved - SAFE_PERMS
    if extra:
        errs.append(f"права сверх одобренных: {', '.join(sorted(extra))}")
    for key in ("sensor", "tools", "test"):
        v = m.get(key)
        if v is not None and (not isinstance(v, list) or not v or not all(isinstance(x, str) for x in v)):
            errs.append(f"{key} — список строк (команда)")
    if not m.get("test"):
        errs.append("нет команды test")
    if m.get("fan") and "ui" not in perms:
        errs.append("кнопки в веере (fan) требуют права ui")
    sets = m.get("settings")
    if sets is not None:                       # настройки для окна настроек (settings.py)
        ok_types = ("int", "float", "bool", "time")
        if not isinstance(sets, list) or not all(
                isinstance(x, dict) and isinstance(x.get("key"), str) and x.get("title")
                and x.get("about") and x.get("type", "int") in ok_types for x in sets):
            errs.append("settings — список настроек: у каждой key, title, about и type "
                        "(int, float, bool или time)")
    return errs


def installed() -> list[dict]:
    st = load_state()
    out = []
    if not config.MODULES.exists():
        return out
    for d in sorted(config.MODULES.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        try:
            m = read_manifest(d)
        except (OSError, ValueError) as e:
            out.append({"name": d.name, "error": str(e), "enabled": False})
            continue
        s = st.get(d.name, {})
        out.append({"name": d.name, "title": m.get("title", d.name),
                    "description": m.get("description", ""), "version": m.get("version", ""),
                    "permissions": m.get("permissions", []), "enabled": bool(s.get("enabled")),
                    "installed": s.get("installed"), "path": str(d), "manifest": m})
    return out


def _cmd_in_dir(d: Path, cmd: list[str]) -> tuple[str, list[str]]:
    return "/bin/sh", ["-c", 'cd "$1" && shift && exec "$@"', "sh", str(d), *cmd]


def module_mcp_servers() -> dict:
    """MCP-серверы включённых модулей для её разговора."""
    servers = {}
    for m in installed():
        if not m.get("enabled") or m.get("error"):
            continue
        tools = m["manifest"].get("tools")
        if not tools:
            continue
        command, args = _cmd_in_dir(Path(m["path"]), tools)
        servers["mod_" + m["name"].replace("-", "_")] = {
            "type": "stdio", "command": command, "args": args,
            "env": {"HEATHER_SOCKET": str(config.CTL_SOCK), "HEATHER_MODULE": m["name"]}}
    return servers


def preflight(path: Path, cmd) -> str:
    """Проверка точки входа без запуска сервиса, сети или действий от имени хозяина."""
    if not isinstance(cmd, list) or not cmd or not all(isinstance(a, str) and "\0" not in a for a in cmd):
        return "неверная команда запуска"
    if not path.is_dir():
        return "нет каталога модуля"
    exe = cmd[0]
    if "/" in exe:
        if not (path / exe).is_file() or not os.access(path / exe, os.X_OK):
            return "не найден исполняемый файл"
    elif not shutil.which(exe):
        return "не найдена программа для запуска"
    if Path(exe).name.startswith("python") and len(cmd) > 1:
        script = next((s for s in cmd[1:] if s not in ("-B", "-u", "-I", "-O", "-s")), "")
        if script.endswith(".py") and not (path / script).is_file():
            return "отсутствует файл запуска"
    return ""


async def terminate(proc):
    """Завершить группу дочернего процесса и обязательно забрать его код выхода."""
    for sig in (15, 9):
        if proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            await asyncio.wait_for(proc.wait(), 1.5)
            return
        except asyncio.TimeoutError:
            continue
    log.warning("Процесс модуля %s не завершился вовремя", proc.pid)


class ModuleTools:
    """Инструменты одного модуля для самой программы, без модели: тот же MCP-сервер модуля по
    stdio, что подключается к её разговору. Так программа сама останавливает куб и ставит
    музыку на паузу, когда хозяина нет (homewatch.py).

        async with ModuleTools("gearcube-guard") as t:
            ok, text = await t.call("gearcube_stop", {"why": "хозяина нет"})

    Модуль не установлен, выключен или не ответил — call вернёт (False, причина), без исключений.
    Сервер живёт, пока открыт блок: presence-snapshot удаляет кадры при выходе сервера."""

    def __init__(self, name: str, timeout: float = 30.0, *, args: tuple[str, ...] = ()):
        self.name = name
        self.timeout = timeout
        self.args = args
        self.proc: asyncio.subprocess.Process | None = None
        self.why = ""
        self._id = 0
        self._serial = asyncio.Lock()

    async def __aenter__(self) -> "ModuleTools":
        spec = module_mcp_servers().get("mod_" + self.name.replace("-", "_"))
        if spec is None:
            self.why = f"модуль {self.name} не установлен, выключен или без инструментов"
            return self
        argv = spec.get("args") or []
        if len(argv) > 4 and argv[0] == "-c" and argv[2] == "sh":
            if issue := preflight(Path(argv[3]), argv[4:]):
                self.why = f"модуль {self.name} недоступен — {issue}"
                return self
        env = {**config.claude_env(), **spec.get("env", {})}
        try:
            self.proc = await asyncio.create_subprocess_exec(
                spec["command"], *spec["args"], *self.args, env=env, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                limit=8 * 1024 * 1024, start_new_session=True)
            await self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                           "clientInfo": {"name": "heather-daemon", "version": "1"}})
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except asyncio.CancelledError:
            await self._close()
            raise
        except (OSError, RuntimeError, asyncio.TimeoutError) as e:
            self.why = f"модуль {self.name} не запустился: {e or type(e).__name__}"
            await self._close()
        return self

    async def __aexit__(self, *_exc) -> None:
        await self._close()

    def _send(self, obj: dict) -> None:
        assert self.proc and self.proc.stdin
        self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())

    async def _rpc(self, method: str, params: dict, timeout: float | None = None) -> dict:
        assert self.proc and self.proc.stdin and self.proc.stdout
        self._id += 1
        rid = self._id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        end = time.monotonic() + (timeout or self.timeout)
        await asyncio.wait_for(self.proc.stdin.drain(), timeout or self.timeout)
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise asyncio.TimeoutError()
            try:
                line = await asyncio.wait_for(self.proc.stdout.readline(), left)
            except ValueError as exc:
                raise RuntimeError("слишком длинный ответ модуля") from exc
            if not line:
                raise RuntimeError("сервер модуля закрылся")
            try:
                resp = json.loads(line)
            except ValueError:
                continue
            if isinstance(resp, dict) and resp.get("id") == rid:
                if "error" in resp:
                    detail = resp["error"]
                    raise RuntimeError(str(detail.get("message", "ошибка") if isinstance(detail, dict) else "ошибка")[:300])
                res = resp.get("result")
                if not isinstance(res, dict):
                    raise RuntimeError("пустой или повреждённый результат")
                return res

    async def call(self, tool: str, args: dict | None = None,
                   timeout: float | None = None) -> tuple[bool, str]:
        ok, message, _ = await self.call_structured(tool, args, timeout)
        return ok, message

    async def call_structured(self, tool: str, args: dict | None = None,
                              timeout: float | None = None) -> tuple[bool, str, dict]:
        if self.proc is None:
            return False, self.why or f"модуль {self.name} недоступен", {}
        try:
            async with self._serial:
                if self.proc is None or self.proc.returncode is not None:
                    return False, f"{tool}: процесс модуля недоступен", {}
                try:
                    res = await self._rpc("tools/call", {"name": tool, "arguments": args or {}}, timeout)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    # Исход неизвестен. Даже поздний ответ не даёт права повторить побочное действие.
                    proc, self.proc = self.proc, None
                    await terminate(proc)
                    raise
                if not isinstance(res.get("content"), list) and not isinstance(res.get("structuredContent"), dict):
                    return False, f"{tool}: нет подтверждения выполнения", {}
        except asyncio.TimeoutError:
            return False, f"{tool}: модуль не ответил вовремя", {}
        except (OSError, RuntimeError) as e:
            return False, f"{tool}: {e}", {}
        text = "\n".join(str(b.get("text", "")) for b in res.get("content") or []
                         if isinstance(b, dict) and b.get("type") == "text").strip()
        data = res.get("structuredContent")
        return not res.get("isError"), text, data if isinstance(data, dict) else {}

    async def _close(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
            await asyncio.wait_for(proc.wait(), 5)
        except (asyncio.TimeoutError, ProcessLookupError, OSError):
            await terminate(proc)


def fan_items() -> list[dict]:
    items = []
    for m in installed():
        if not m.get("enabled") or "ui" not in m.get("permissions", []):
            continue
        for it in m["manifest"].get("fan") or []:
            if isinstance(it, dict) and it.get("id") and it.get("title"):
                svg = str(it.get("svg", ""))
                if not svg.lstrip().startswith("<svg") or "<script" in svg.lower() or "on" in re.findall(r"\s(on)\w+=", svg):
                    svg = ""
                items.append({"id": str(it["id"]), "title": str(it["title"])[:60], "svg": svg,
                              "module": m["name"]})
    return items[:4]


class Sensors:
    """Держит процессы-датчики включённых модулей запущенными."""

    def __init__(self, on_event_line):
        self.procs: dict[str, asyncio.subprocess.Process] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.sensor_versions = {}
        self.restarts: dict[str, list[float]] = {}
        self.on_event_line = on_event_line     # (module, text) — вывод датчика в журнал
        self.on_failed = None                  # (module, reason) — датчик выключен из-за падений

    def sync(self) -> None:
        want = {m["name"]: m for m in installed()
                if m.get("enabled") and not m.get("error") and m["manifest"].get("sensor")}
        for name in list(self.tasks):
            if name not in want:
                self.stop(name)
        for name, m in want.items():
            path = Path(m["path"])
            try:
                inode = path.stat().st_ino
            except OSError:
                self.stop(name)
                continue
            version = (inode, tuple(m["manifest"]["sensor"]), m["manifest"].get("version"))
            if name in self.tasks and self.sensor_versions.get(name) != version:
                self.stop(name)
                self.restarts.pop(name, None)
            if name not in self.tasks or self.tasks[name].done():
                self.sensor_versions[name] = version
                self.tasks[name] = asyncio.create_task(self._run(name, Path(m["path"]),
                                                                 m["manifest"]["sensor"]))

    async def _run(self, name: str, path: Path, cmd: list[str]) -> None:
        while True:
            env = dict(os.environ)
            for k in config.SECRET_ENV_KEYS:
                env.pop(k, None)
            env.update({"HEATHER_SOCKET": str(config.CTL_SOCK), "HEATHER_MODULE": name,
                        "PYTHONUNBUFFERED": "1"})
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd, cwd=str(path), env=env, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True)
            except OSError as e:
                log.error("датчик %s не запустился: %s", name, e)
                proc = None
            if proc:
                self.procs[name] = proc
                log.info("датчик %s запущен (pid %d)", name, proc.pid)
                assert proc.stdout
                try:
                    while True:
                        line = await proc.stdout.readline()
                        if not line:
                            break
                        self.on_event_line(name, line.decode("utf-8", "replace").rstrip()[:500])
                    await asyncio.wait_for(proc.wait(), 2)
                except Exception:
                    log.exception("Ошибка чтения датчика %s", name)
                finally:
                    if self.procs.get(name) is proc:
                        self.procs.pop(name, None)
                    await terminate(proc)
                log.warning("датчик %s завершился (код %s)", name, proc.returncode)
            now = time.time()
            hist = [t for t in self.restarts.get(name, []) if now - t < 3600] + [now]
            self.restarts[name] = hist
            if len(hist) == 3:
                from . import module_install
                try:
                    if await asyncio.to_thread(module_install.recover_sensor, name, path.stat().st_ino):
                        self.restarts.pop(name, None)
                        asyncio.get_running_loop().call_soon(self.sync)
                        log.warning("Модуль %s возвращён к предыдущей версии после трёх сбоев", name)
                        return
                except (OSError, ValueError):
                    log.exception("Не удалось проверить предыдущую версию %s", name)
            if len(hist) > 5:
                log.error("датчик %s падает слишком часто — выключаю", name)
                set_enabled(name, False)
                if self.on_failed:
                    self.on_failed(name, "падал больше 5 раз за час")
                return
            await asyncio.sleep(min(60, 5 * len(hist)))

    def send(self, name: str, obj: dict) -> bool:
        proc = self.procs.get(name)
        if not proc or not proc.stdin or proc.returncode is not None:
            return False
        try:
            proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
            return True
        except (BrokenPipeError, ConnectionResetError):
            return False

    def stop(self, name: str) -> None:
        self.sensor_versions.pop(name, None)
        t = self.tasks.pop(name, None)
        if t:
            t.cancel()
        proc = self.procs.pop(name, None)
        if proc and proc.returncode is None:
            try:
                os.killpg(proc.pid, 15)
            except (ProcessLookupError, PermissionError):
                pass

    def stop_all(self) -> None:
        for name in list(self.tasks):
            self.stop(name)
