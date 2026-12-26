"""Клиент Claude Code. ChatProcess поддерживает диалог по stream-json, oneshot выполняет один запрос."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import time
import uuid
from typing import AsyncIterator

from . import config

log = logging.getLogger("heather.claude")

STREAM_LIMIT = 64 * 1024 * 1024     # строки stream-json бывают большими (вывод инструментов)

# Сторож реплики. Модель молчит дольше STALL_SEC (и это не работа инструмента) — процесс
# считается зависшим: так было каждое утро после сна компьютера (соединение за ночь умерло,
# реплика висела до перезапуска демона). Пока работает инструмент, ждём дольше: кнопка
# «Разрешить» живёт до 14 минут, долгие команды и поиски — тоже минуты.
STALL_SEC = 180
DEEP_STALL_SEC = 15 * 60            # «подумай как следует» (Opus): долгое молчание — норма
TOOL_STALL_SEC = 25 * 60

CHAT_DISALLOWED = ["Workflow", "ScheduleWakeup", "AskUserQuestion", "ReportFindings"]
BACKGROUND_WEB_TOOLS = ["WebSearch", "WebFetch"]
# Страховка на случай, если смена сессии (brain.py) не сработала: сжать разговор самим Claude Code.
AUTOCOMPACT_TOKENS = 350_000

# Усилие мысли (--effort) — одно для всех её запусков, medium.
# Флаг ставится явно в каждом запуске (base_args), чтобы не зависеть ни от настроек хозяина,
# ни от умолчания модели. «Подумай как следует» его тоже не повышает.
EFFORT = "medium"


def no_memory_settings() -> dict:
    """Настройки для вызовов, которым её CLAUDE.md (правила и вся горячая память, ~32 тыс.
    токенов) не нужен: нервная система, записка-передача, проверка кадра."""
    from pathlib import Path
    return {"claudeMdExcludes": [str(Path.home() / ".claude/CLAUDE.md"),
                                 str(config.HOME / "CLAUDE.md")]}


def settings_arg(settings: dict | None = None) -> list[str]:
    """Один --settings с настройками вызова и входом к моделям (config.BACKEND: адрес и помощник
    ключа). Claude Code не объединяет два флага --settings — остаётся последний, поэтому всё собирается в один JSON. Настроек нет — флага нет."""
    merged = config.backend_settings()
    env = {**(merged.get("env") or {}), **((settings or {}).get("env") or {})}
    old_hooks = merged.get("hooks") or {}
    merged.update(settings or {})
    if old_hooks and (settings or {}).get("hooks"):
        merged["hooks"] = {**old_hooks, **{event: [*old_hooks.get(event, []), *entries]
                                           for event, entries in settings["hooks"].items()}}
    if env:
        merged["env"] = env
    return ["--settings", json.dumps(merged, ensure_ascii=False)] if merged else []


def base_args(model: str, effort: str | None = None, settings: dict | None = None) -> list[str]:
    """Начало команды любого её запуска (разговор и разовые вызовы).
    effort: None — общее для всех (EFFORT), "" — без флага, иначе — своё значение.
    settings — настройки Claude Code для этого вызова (см. settings_arg)."""
    args = [config.CLAUDE_BIN, "-p", "--model", model,
            "--setting-sources", "project", "--disable-slash-commands"]
    if effort is None:
        effort = EFFORT
    if effort:
        args += ["--effort", effort]
    return args + settings_arg(settings)


def mcp_config(role: str, client: str = "") -> str:
    """JSON для --mcp-config: её инструменты (mcp_server.py) + инструменты модулей."""
    servers = {
        "heather": {
            "type": "stdio",
            "command": "/usr/bin/python3",
            "args": ["-I", str(config.APP / "heather" / "mcp_server.py")],
            "env": {"HEATHER_SOCKET": str(config.CTL_SOCK), "HEATHER_ROLE": role},
        }
    }
    if role == "chat":
        from .modules import module_mcp_servers   # поздний импорт: модули могут меняться
        servers.update(module_mcp_servers())
    return json.dumps({"mcpServers": servers}, ensure_ascii=False)


def _env(role: str) -> dict:
    env = config.claude_env()
    env.setdefault("MCP_TOOL_TIMEOUT", "900000")     # ожидание кнопки «Разрешить» — до 15 мин
    env["HEATHER_ROLE"] = role                        # для сторожа (guard.py)
    return env


class ClaudeError(Exception):
    pass


class ModelTimeout(ClaudeError):
    """Изолированный вызов не завершился за заданное время."""


class InvalidModelOutput(ClaudeError):
    """Вызов завершился, но выход не соответствует протоколу."""


class SessionLost(ClaudeError):
    """--resume не нашёл сессию — начать новую."""


class ContentFiltered(ClaudeError):
    """Z.ai остановил запрос или генерацию по фильтру содержимого (400 / 1301)."""


def _filtered_error(value) -> bool:
    """Provider error envelopes may be plain text or JSON forwarded by the CLI."""
    if isinstance(value, dict):
        return str(value.get("code")) == "1301" or _filtered_error(value.get("error"))
    if not isinstance(value, str):
        return False
    return bool(re.search(r'(?:\[\s*1301\s*\]|["\x27]?code["\x27]?\s*[:=]\s*["\x27]?1301\b)', value, re.I))


def _user_message(content: list[dict]) -> bytes:
    msg = {"type": "user", "message": {"role": "user", "content": content}}
    return (json.dumps(msg, ensure_ascii=False) + "\n").encode()


class ChatProcess:
    def __init__(self, *, model: str, system_prompt: str, session_id: str, resume: bool,
                 role: str = "chat", permission_mode: str = "auto", effort: str | None = None,
                 extra: list[str] | None = None, stall_sec: float = STALL_SEC):
        self.model = model
        self.system_prompt = system_prompt
        self.session_id = session_id
        self.module_client = uuid.uuid4().hex  # runtime instance; SDK can rename or resume a conversation
        self.resume = resume
        self.role = role
        self.permission_mode = permission_mode
        self.effort = EFFORT if effort is None else effort
        self.extra = extra or []
        self.stall_sec = stall_sec
        self.proc: asyncio.subprocess.Process | None = None
        self._q: asyncio.Queue = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []
        self._stderr_tail: list[str] = []
        self.lock = asyncio.Lock()

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def start(self) -> None:
        args = base_args(self.model, self.effort) + [
            "--input-format", "stream-json", "--output-format", "stream-json",
            "--include-partial-messages", "--verbose",
            "--system-prompt", self.system_prompt,
            "--permission-mode", self.permission_mode,
            "--permission-prompt-tool", "mcp__heather__permission",
            "--mcp-config", mcp_config(self.role, self.module_client), "--strict-mcp-config",
            "--disallowedTools", ",".join(CHAT_DISALLOWED + (BACKGROUND_WEB_TOOLS if self.role == "chat" else [])),
            "--autocompact", str(AUTOCOMPACT_TOKENS),
        ]
        args += ["--resume", self.session_id] if self.resume else ["--session-id", self.session_id]
        args += self.extra
        log.info("запуск %s (%s, усилие %s, сессия %s%s)", self.role, self.model,
                 self.effort or "—", self.session_id[:8], ", продолжение" if self.resume else "")
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *args, cwd=str(config.HOME), env=_env(self.role), limit=STREAM_LIMIT,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True)
        except OSError as e:
            raise ClaudeError(f"не запустился claude ({config.CLAUDE_BIN}): {e}") from None
        self._q = asyncio.Queue()
        self._stderr_tail = []
        self._tasks = [asyncio.create_task(self._read_stdout()),
                       asyncio.create_task(self._read_stderr())]

    async def _read_stdout(self) -> None:
        proc = self.proc            # stop() обнуляет self.proc — держим свою ссылку
        assert proc and proc.stdout
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                try:
                    obj = json.loads(line)
                except ValueError:
                    log.debug("не JSON: %s", line[:200])
                    continue
                if obj.get("type") == "system" and obj.get("subtype") == "init":
                    sid = obj.get("session_id")
                    if sid:
                        self.session_id = sid
                await self._q.put(obj)
        except asyncio.CancelledError:
            return                  # stop(): процесс гасим сами, «выход» сообщать некому
        except (asyncio.LimitOverrunError, ValueError) as e:
            log.error("слишком длинная строка из claude: %s", e)
            _kill_group(proc)
        rc = await proc.wait()
        await self._q.put({"type": "__exit__", "code": rc})

    async def _read_stderr(self) -> None:
        proc = self.proc
        assert proc and proc.stderr
        while True:
            try:
                line = await proc.stderr.readline()
            except (asyncio.CancelledError, ValueError):
                return
            if not line:
                break
            text = line.decode("utf-8", "replace").rstrip()
            if text:
                self._stderr_tail = (self._stderr_tail + [text])[-30:]
                log.debug("[claude %s] %s", self.role, text)

    async def turn(self, content: list[dict] | str) -> AsyncIterator[dict]:
        """Одна реплика. Выдаёт:
          {"kind": "delta", "text": накопленный текст текущего блока}
          {"kind": "tool", "name": ..., "input": {...}, "id": ..., "final": bool}
          {"kind": "tool_result", "id": ..., "name": ..., "error": bool, "text": ...}  —
              инструмент отработал: error — отказ (is_error), text — первые знаки ответа
          {"kind": "usage", "usage": {...}, "model": ..., "main": bool}  — расход одного запроса
          {"kind": "text", "text": полный текст ответа,
           "final": текст после последнего вызова инструмента}   — в конце
          {"kind": "result", "raw": {...}}
        Бросает SessionLost / ClaudeError."""
        if not self.alive:
            await self.start()
        assert self.proc and self.proc.stdin
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        try:
            self.proc.stdin.write(_user_message(content))
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as e:
            raise ClaudeError(f"процесс claude закрылся: {e}") from None

        parts: list[str] = []          # законченные текстовые блоки
        current = ""                   # блок, который сейчас пишется
        after_tool = 0                 # parts[after_tool:] — написано после последнего инструмента
        pending: set[str] = set()      # инструменты, которые сейчас работают
        counted: set[str] = set()      # ответы модели, чей расход уже учтён
        flying: dict = {}              # ответы, которые сейчас пишутся: кто пишет → расход
        tools: dict[str, str] = {}     # id вызова инструмента → его имя (для результата)
        while True:
            limit = TOOL_STALL_SEC if pending else self.stall_sec
            waited = time.monotonic()
            try:
                obj = await asyncio.wait_for(self._q.get(), limit)
            except asyncio.TimeoutError:
                _kill_group(self.proc)
                raise ClaudeError(f"модель молчит {int(limit)} с — обрываю реплику") from None
            waited = time.monotonic() - waited
            if waited > 60 and not pending:      # данные, чтобы подобрать порог сторожа
                log.info("модель молчала %d с (%s)", waited, self.role)
            t = obj.get("type")
            top = obj.get("parent_tool_use_id") is None      # не подзадача (Agent)
            if t == "__exit__":
                tail = "\n".join(self._stderr_tail[-8:])
                if self.resume and "No conversation found" in tail:
                    raise SessionLost(tail)
                raise ClaudeError(f"claude завершился (код {obj.get('code')}): {tail[-600:]}")
            if t == "stream_event":
                ev = obj.get("event") or {}
                et = ev.get("type")
                if et == "message_start" and top:
                    pending.clear()              # модель снова пишет — её инструменты отработали
                # расход запроса: вход известен в начале ответа, выход — только в конце
                who = obj.get("parent_tool_use_id")
                if et == "message_start":
                    m0 = ev.get("message") or {}
                    flying[who] = {"id": m0.get("id"), "model": m0.get("model", ""),
                                   "usage": dict(m0.get("usage") or {})}
                elif et == "message_delta" and who in flying:
                    flying[who]["usage"].update(
                        {k: v for k, v in (ev.get("usage") or {}).items() if isinstance(v, int)})
                elif et == "message_stop" and who in flying:
                    done = flying.pop(who)
                    if done["id"] and done["id"] not in counted and done["usage"]:
                        counted.add(done["id"])
                        yield {"kind": "usage", "usage": done["usage"], "model": done["model"],
                               "main": top}
                if not top:
                    continue                     # текст подзадачи в её ответ не идёт
                if et == "content_block_start":
                    cb = ev.get("content_block") or {}
                    if cb.get("type") == "text":
                        current = ""
                    elif cb.get("type") in ("tool_use", "server_tool_use"):
                        if current.strip():
                            parts.append(current.strip())
                            current = ""
                        after_tool = len(parts)
                        yield {"kind": "tool", "name": cb.get("name", ""), "input": {}, "id": cb.get("id")}
                elif et == "content_block_delta":
                    d = ev.get("delta") or {}
                    if d.get("type") == "text_delta":
                        current += d.get("text", "")
                        yield {"kind": "delta", "text": "\n\n".join(parts + [current]).strip()}
                elif et == "content_block_stop":
                    if current.strip():
                        parts.append(current.strip())
                    current = ""
            elif t == "assistant":
                # полные блоки — уточняем инструменты (имя и аргументы)
                msg = obj.get("message") or {}
                for block in msg.get("content") or []:
                    if block.get("type") == "tool_use":
                        if block.get("id"):
                            pending.add(block["id"])
                        if block.get("id"):
                            tools[block["id"]] = str(block.get("name") or "")
                        if top:
                            yield {"kind": "tool", "name": block.get("name", ""),
                                   "input": block.get("input") or {}, "final": True,
                                   "id": block.get("id")}
                usage, mid = msg.get("usage"), msg.get("id")
                writing = any(f["id"] == mid for f in flying.values())   # учтётся в конце ответа
                if usage and mid and mid not in counted and not writing \
                        and msg.get("model") != "<synthetic>":
                    counted.add(mid)
                    yield {"kind": "usage", "usage": usage, "model": msg.get("model", ""),
                           "main": top}
            elif t == "user":
                # результаты инструментов: эти инструменты отработали
                content = (obj.get("message") or {}).get("content")
                for block in content if isinstance(content, list) else []:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        pending.discard(block.get("tool_use_id"))
                        if top:
                            name = tools.get(block.get("tool_use_id"), "")
                            result = {"kind": "tool_result", "id": block.get("tool_use_id"),
                                      "name": name, "error": bool(block.get("is_error")),
                                      "text": _result_head(block)}
                            if not result["error"] and name in (
                                    "mcp__mod_image_gen__generate_image", "mcp__mod_image_gen__generate_images",
                                    "mcp__mod_image_gen__image_gen_status"):
                                # В серии метки следующих кадров выходят за 300 знаков журнала.
                                result["image_names"] = re.findall(
                                    r"\[img:tmp/gen/([0-9]{8}-[0-9]{6}-[a-f0-9]{4}\.(?:png|jpg|webp))\]",
                                    _result_head(block, 16384))
                            yield result
            elif t == "result":
                if current.strip():
                    parts.append(current.strip())
                text = "\n\n".join(parts).strip()
                if obj.get("is_error"):
                    errors = obj.get("errors") or []
                    if not isinstance(errors, list):
                        errors = [errors]
                    if any(_filtered_error(error) for error in [obj.get("result"), obj.get("error"), *errors]):
                        raise ContentFiltered("Z.ai отказал в обработке (1301)")
                    raise ClaudeError(str(obj.get("result") or obj.get("subtype") or "ошибка"))
                # final — только то, что написано после последнего вызова инструмента: для
                # служебных реплик (дежурство, нервная система) показывается лишь оно
                yield {"kind": "text", "text": text,
                       "final": "\n\n".join(parts[after_tool:]).strip()}
                yield {"kind": "result", "raw": obj}
                return

    async def stop(self) -> None:
        proc = self.proc
        if proc is None:
            return
        if proc.returncode is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                await asyncio.wait_for(proc.wait(), 5)
            except (asyncio.TimeoutError, ProcessLookupError, BrokenPipeError):
                _kill_group(proc)
                try:
                    await asyncio.wait_for(proc.wait(), 3)
                except asyncio.TimeoutError:
                    pass
        for t in self._tasks:
            t.cancel()
        self._tasks = []
        self.proc = None
        # если кто-то ещё ждёт ответа этого процесса — пусть узнает, что его больше нет
        self._q.put_nowait({"type": "__exit__", "code": None})

    def interrupt(self) -> None:
        """Прервать текущий ответ (процесс перезапустится при следующей реплике)."""
        if self.proc and self.proc.returncode is None:
            _kill_group(self.proc)


def _result_head(block: dict, limit: int = 300) -> str:
    """Первые знаки ответа инструмента (для журнала действий и распознавания «та же ошибка»)."""
    content = block.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(str(x.get("text") or "") for x in content
                        if isinstance(x, dict) and x.get("type") == "text")
    else:
        text = ""
    return " ".join(text.split())[:limit]


def _kill_group(proc) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def new_session_id() -> str:
    return str(uuid.uuid4())


async def oneshot(prompt: str | list[dict], *, model: str, system_prompt: str | None = None,
                  append_system_prompt: str | None = None, tools: str | None = "",
                  json_schema: dict | None = None, timeout: float = 300,
                  role: str = "nerves", permission_mode: str | None = None,
                  with_mcp: bool = False, effort: str | None = None,
                  session_id: str | None = None, resume: str | None = None,
                  persist: bool = False, cwd: str | None = None,
                  add_dirs: list[str] | None = None,
                  extra_settings: dict | None = None) -> dict:
    """Один вызов. Возвращает {"text", "data" (по json_schema), "raw", "session_id"}.
    effort=None — общее для всех запусков (EFFORT)."""
    args = base_args(model, effort, extra_settings)
    if isinstance(prompt, list):
        args += ["--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
        request = _user_message(prompt)
    else:
        args += ["--output-format", "json"]
        request = prompt.encode()
    if system_prompt is not None:
        args += ["--system-prompt", system_prompt]
    if append_system_prompt:
        args += ["--append-system-prompt", append_system_prompt]
    if tools is not None:
        args += ["--tools", tools]     # "" — без инструментов
    if role == "chat":
        args += ["--disallowedTools", ",".join(BACKGROUND_WEB_TOOLS)]
    if json_schema is not None:
        args += ["--json-schema", json.dumps(json_schema, ensure_ascii=False)]
    if permission_mode:
        args += ["--permission-mode", permission_mode]
    if with_mcp:
        args += ["--mcp-config", mcp_config(role), "--strict-mcp-config",
                 "--permission-prompt-tool", "mcp__heather__permission"]
    else:
        args += ["--strict-mcp-config"]
    for d in add_dirs or []:
        args += ["--add-dir", d]
    if resume:
        args += ["--resume", resume]
    elif session_id:
        args += ["--session-id", session_id]
    if not persist and not resume and not session_id:
        args += ["--no-session-persistence"]

    try:
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=cwd or str(config.HOME), env=_env(role), limit=STREAM_LIMIT,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, start_new_session=True)
    except OSError as e:
        raise ClaudeError(f"{role}: не запустился claude: {e}") from None
    try:
        out, err = await asyncio.wait_for(proc.communicate(request), timeout)
    except asyncio.TimeoutError:
        _kill_group(proc)
        await proc.wait()
        raise ModelTimeout(f"{role}: нет ответа за {int(timeout)} с")
    except asyncio.CancelledError:
        _kill_group(proc)
        raise
    if proc.returncode != 0 and not out:
        raise ClaudeError(f"{role}: код {proc.returncode}: {err.decode('utf-8', 'replace')[-600:]}")
    if isinstance(prompt, list):
        raw = None
        for line in reversed(out.splitlines()):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "result":
                raw = event
                break
        if raw is None:
            raise InvalidModelOutput(f"{role}: нет итогового события от модели")
    else:
        try:
            raw = json.loads(out)
        except ValueError:
            raise InvalidModelOutput(f"{role}: не JSON")
    if raw.get("is_error"):
        raise ClaudeError(f"{role}: {raw.get('result') or raw.get('subtype')}")
    text = raw.get("result") or ""
    data = None
    if json_schema is not None:
        data = raw.get("structured_output")
        if data is None:
            try:
                data = json.loads(text)
            except ValueError:
                raise InvalidModelOutput(f"{role}: ответ не по схеме")
    return {"text": text, "data": data, "raw": raw, "session_id": raw.get("session_id"),
            "usage": model_usage(raw)}


def model_usage(raw: dict) -> list[dict]:
    """Расход одного вызова `claude -p` по моделям — из поля modelUsage ответа."""
    out = []
    mu = raw.get("modelUsage")
    for model, u in (mu.items() if isinstance(mu, dict) else []):
        if not isinstance(u, dict):
            continue
        out.append({"model": model, "requests": int(raw.get("num_turns") or 1),
                    "inp": int(u.get("inputTokens") or 0),
                    "cw": int(u.get("cacheCreationInputTokens") or 0),
                    "cr": int(u.get("cacheReadInputTokens") or 0),
                    "out": int(u.get("outputTokens") or 0)})
    return out


def context_of(usage: dict) -> int:
    """Размер контекста запроса: всё, что модель прочитала на входе."""
    return (int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
            + int(usage.get("cache_read_input_tokens") or 0))
