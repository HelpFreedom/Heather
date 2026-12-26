"""Plan and run bounded, reproducible numerical experiments in the Study sandbox."""
from __future__ import annotations

import ast
import asyncio
import builtins
import io
import json
import math
import random
import re
import signal
import statistics
import tempfile
import tokenize
from contextlib import ExitStack
from hashlib import sha256
from itertools import islice
from pathlib import Path

from . import study_console, study_files
from .study_script_worker import MAX_CODE, MAX_INPUT, MAX_SOURCES, PROTOCOL, SECCOMP_LIBRARY, strict_json, valid_result


WORKER = Path(__file__).with_name("study_script_worker.py")
PYTHON = Path("/usr/bin/python3")
VERSION = PROTOCOL
TEXT = {"type": "string"}
DEPENDENCIES = {"type": "array", "maxItems": 1, "items": {"enum": ["pycryptodomex"]}}
SOURCE_SCHEMA = {"type": "object", "properties": {
    "name": {**TEXT, "pattern": "^[A-Za-z][A-Za-z0-9_]{0,31}$"},
    "input": {**TEXT, "enum": ["json", "csv"]}, "url": TEXT},
    "required": ["name", "input", "url"], "additionalProperties": False}
SCHEMA = {"type": "object", "properties": {
    "code": {**TEXT, "maxLength": MAX_CODE},
    "input": {**TEXT, "enum": ["synthetic", "files", "json", "csv"]},
    "sources": {"type": "array", "maxItems": MAX_SOURCES, "items": SOURCE_SCHEMA}, "dependencies": DEPENDENCIES,
    "url": TEXT}, "required": ["code", "input", "url"], "additionalProperties": False}
GUIDE = (
    " Для численной проверки можешь написать собственный Python-скрипт в study_script (до 256 КиБ UTF-8). "
    "Пиши на обычном Python. Можно использовать классы, обработку исключений и стандартные "
    "модули для расчётов, включая collections, datetime, decimal, math, re и statistics. "
    "Для стороннего Cryptodome.Hash.keccak объяви dependencies=['pycryptodomex']. Пакет проверяется до запуска. "
    "Доступны также mean, median, stdev и sqrt. Для сетевых данных используй fetch. "
    "Ранее сохранённые локальные таблицы доступны в study_data. Узнай имена через list_files('*.json') "
    "или glob.glob('study_data/*.csv'). Читай и сохраняй через with open('имя.csv', ...) или pathlib.Path. "
    "Выбирай input=files, когда вычисление читает нужный рабочий файл. Просмотр списка подтверждает только состав папки. "
    "Присвой переменной result число, логическое значение или компактную коллекцию чисел. "
    "Для примера input=synthetic и url пустой. Для выгрузки input=json или csv и url из известных "
    "источников. Переменная data содержит JSON или список словарей CSV (ячейки — строки). "
    "Когда нужны дополнительные выгрузки, объяви их в sources: name, input, url. "
    "Вызов fetch('имя') во время расчёта получает выгрузку по HTTPS. Используй точные адреса из материалов "
    "или сообщения хозяина. Например: rows = fetch('observations'); result = median([float(r['value']) for r in rows]). "
    "При отсутствии исходных наблюдений опусти study_script и укажи, каких данных не хватает. "
    "Для проверки на наблюдениях нельзя заменять вход случайными числами, вымышленной таблицей или result=False. "
    "input=synthetic подходит для отдельного модельного примера с явно указанными допущениями. "
    "Если вопрос решит штатная структурированная проба trial_spec, используй её. Иначе поле можно опустить."
)
ERRORS = {
    "invalid_input": "неверный формат входа песочницы",
    "source_unavailable": "источник не разрешён в этом ходе", "budget": "публичная загрузка отложена",
    "unsupported_syntax": "предыдущая версия песочницы отклонила код",
    "module_unavailable": "модуль недоступен. Проверь имя, объяви поддерживаемую стороннюю зависимость или выбери стандартную библиотеку",
    "capability_denied": "операция требует доступа за пределами вычислительного процесса",
    "isolation_unavailable": "не удалось подготовить изолированный процесс Python",
    "file_limit": "превышен объём или число файловых операций",
    "file_cancelled": "файловая операция отменена при смене задачи",
    "invalid_protocol": "песочница вернула некорректный ответ",
    "syntax": "синтаксическая ошибка", "calculation_error": "ошибка при вычислении",
    "script_size": "слишком большой скрипт", "input_size": "слишком большой вход",
    "unused_input": "скрипт не читает переданные данные", "invalid_data": "выгрузка не читается в выбранном формате",
    "invalid_result": "нужно записать небольшой численный результат в result",
    "resource_limit": "исчерпаны ресурсы песочницы", "unavailable": "песочница недоступна",
    "timeout": "истекло время выполнения", "invalid_script": "некорректное описание скрипта",
}
REPAIRABLE = {"syntax", "unsupported_syntax", "invalid_result", "calculation_error", "module_unavailable", "capability_denied"}
ERRORS.update(dependency_blocked="обнаружен риск сторонней зависимости; выбери другой способ",
              dependency_unverified="не удалось подтвердить версию и целостность зависимости; доступны штатные библиотеки")
REPAIRABLE.update(("dependency_unverified", "dependency_blocked"))


def available(core):
    return study_console.available(core) and all(p.is_file() for p in (PYTHON, WORKER, Path(SECCOMP_LIBRARY)))


def valid_tool_id(value):
    return type(value) is int and 0 < value < 2**63


def valid_tool_spec(value, output="numeric"):
    if not isinstance(value, dict) or value.keys() != {"name", "description", "expected"}:
        return False
    name, description = value["name"], value["description"]
    return (isinstance(name, str) and re.fullmatch(r"[\w][\w -]{0,63}", name) is not None
            and isinstance(description, str) and bool(description.strip()) and len(description) <= 240
            and description.isprintable() and valid_result(value["expected"], output))


def same_result(value, expected):
    if isinstance(value, dict) and isinstance(expected, dict):
        return value.keys() == expected.keys() and all(same_result(v, expected[k]) for k, v in value.items())
    if isinstance(value, list) and isinstance(expected, list):
        return len(value) == len(expected) and all(same_result(a, b) for a, b in zip(value, expected))
    return value == expected and isinstance(value, bool) == isinstance(expected, bool)


def spec(value):
    if not isinstance(value, dict):
        return None
    code, kind, url = (value.get(key) for key in ("code", "input", "url"))
    if not isinstance(code, str) or not code.strip() or len(code) > MAX_CODE or not isinstance(url, str):
        return None
    try:
        if len(code.encode()) > MAX_CODE:
            return None
    except UnicodeError:
        return None
    if kind not in ("synthetic", "files", "json", "csv") or (kind in ("synthetic", "files")) != (url == ""):
        return None
    dependencies = value.get("dependencies", [])
    if dependencies not in ([], ["pycryptodomex"]):
        return None
    sources = value.get("sources", [])
    if not isinstance(sources, list) or len(sources) > MAX_SOURCES:
        return None
    names, urls = set(), {url}
    for source in sources:
        if not isinstance(source, dict) or source.keys() != {"name", "input", "url"}:
            return None
        name, addr = source["name"], source["url"]
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", name)
                or name in names or source["input"] not in ("json", "csv")
                or not isinstance(addr, str) or not addr or addr in urls):
            return None
        names.add(name)
        urls.add(addr)
    if any(addr != study_console.dataset_url(addr) for addr in urls if addr):
        return None
    out = {"code": code, "input": kind, "url": url}
    if dependencies:
        out["dependencies"] = dependencies.copy()
    if sources:
        out["sources"] = [dict(source) for source in sources]
    return out


# Fast negative check for short literal/arithmetic proposals. Unknown code always goes
# to the existing sandbox. This is neither a Python allowlist nor proof of a valid input.
_ARITHMETIC_NAMES = set("abs all any bool dict enumerate float int len list max mean median min range "
                        "reversed round set sorted sqrt stdev str sum tuple zip".split())
_ARITHMETIC_ATTRS = ({"append", "extend", "count", "items", "values"}
                     | {name for name in vars(math) if not name.startswith("_")}
                     | set(random.__all__) | set(statistics.__all__))


def independent_of_input(program):
    if program["input"] == "synthetic" or len(program["code"]) > 8192:
        return False
    code = program["code"]
    try:
        # Bound parser depth and work in the daemon even for ill-formed model output.
        tokens = tokenize.generate_tokens(io.StringIO(code).readline)
        if next(islice(tokens, 512, None), None) is not None:
            return False
        nodes = list(ast.walk(ast.parse(code)))
    except (SyntaxError, ValueError, RecursionError, tokenize.TokenError):
        return False
    # Local assignments can shadow a builtin or a supplied input on only some paths.
    # Such names cannot be subtracted from possible input references.
    locals_ = {n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    locals_.difference_update(vars(builtins), {"data", "fetch", "list_files", "STUDY_DIR"})
    known = locals_ | _ARITHMETIC_NAMES
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in ("math", "random", "statistics"):
                    return False
                bound = alias.asname or alias.name
                if bound not in vars(builtins) and bound not in ("data", "fetch", "list_files", "STUDY_DIR"):
                    known.add(bound)
        elif isinstance(node, (ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return False
        elif isinstance(node, ast.Attribute) and node.attr not in _ARITHMETIC_ATTRS:
            return False
    return all(n.id in known for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load))


def proposal(value):
    """Admission for an optional Study experiment. Chat still uses the execution API."""
    program = spec(value)
    return program if program and not independent_of_input(program) else None


def urls(program):
    return ({program["url"]} if program["url"] else set()) | {s["url"] for s in program.get("sources", [])}


def mentioned_urls(text):
    return {url.rstrip(".,;:!?") for url in re.findall(r"""https://[^\s<>()\[\]{}"'«»]+""", text or "")}


def error_text(outcome):
    message = ERRORS.get(outcome["status"], "не удалось получить публичные данные")
    if outcome.get("status") == "unused_input":
        if outcome.get("input") == "files":
            message = "скрипт не прочитал рабочий файл и не запросил перечень файлов"
        elif outcome.get("input") in ("json", "csv"):
            message = "расчёт не использовал переданную таблицу data"
    if outcome.get("construct"):
        message += f" ({outcome['construct']})"
    if outcome.get("error"):
        message += f" ({outcome['error']})"
    if outcome.get("line"):
        message += f", строка {outcome['line']}"
    return message


def _valid_shape(value, depth=0):
    if type(value) is str:
        return value in ("dict", "list", "str", "int", "float", "bool", "NoneType")
    if depth >= 5:
        return False
    if isinstance(value, list):
        return len(value) <= 1 and all(_valid_shape(v, depth + 1) for v in value)
    return (isinstance(value, dict) and len(value) <= 6
            and all(0 < len(k) <= 48 and all(c.isalnum() or c in "_- " for c in k)
                    and _valid_shape(v, depth + 1) for k, v in value.items()))


def _worker_result(reply, shape_names, line_count, output="numeric"):
    # The authored program and worker share a process. Only the parent issues receipts
    # or controls scheduling. Treat every byte written to the protocol pipe as untrusted.
    status = reply.get("status")
    if status == "ok":
        if set(reply) == {"status", "value"} and valid_result(reply["value"], output):
            return {"status": "ok", "value": reply["value"]}
        return {"status": "invalid_result"}
    if not isinstance(status, str) or status not in {
        "syntax", "calculation_error", "capability_denied", "module_unavailable", "isolation_unavailable",
        "invalid_result", "resource_limit", "unused_input", "invalid_data", "input_size", "invalid_input",
    } or reply.keys() - {"status", "line", "error", "shapes"}:
        return {"status": "invalid_protocol"}
    out = {"status": status}
    line, name, shapes = (reply.get(k) for k in ("line", "error", "shapes"))
    if type(line) is int and 0 < line <= line_count:
        out["line"] = line
    if isinstance(name, str) and len(name) <= 64 and name.isidentifier():
        error_cls = getattr(builtins, name, None)
        if isinstance(error_cls, type) and issubclass(error_cls, BaseException):
            out["error"] = name
    if isinstance(shapes, dict) and shapes.keys() <= shape_names and all(_valid_shape(v) for v in shapes.values()):
        out["shapes"] = shapes
    return out


async def execute(program, *, cache, clock, before_fetch=None, still_current=None, file_scope=None, inputs=None,
                  params=None, example=False, output="numeric"):
    program = spec(program)
    if not program or output not in ("numeric", "public_text"):
        return {"status": "invalid_script"}
    code = program["code"].encode()
    sources = {s["name"]: s for s in program.get("sources", ())}
    used = set()
    files = study_files.Files(scope=file_scope, inputs=inputs)
    line_count = len(code.splitlines()) + 1
    record = {"version": VERSION, **program, "resources": [], "code_sha256": sha256(code).hexdigest()}

    async def download(name, url, kind):
        if before_fetch and (denied := before_fetch(url, bool(cache and url in cache))):
            return None, denied
        raw, origin = await study_console._input(url, cache, max_cached=1 + MAX_SOURCES)
        if raw is None:
            return None, {**origin, "failed_url": url}
        receipt = {"name": name, "url": url, "input": kind, "sha256": sha256(raw).hexdigest(),
                   "bytes": len(raw), "read_at": clock(), "cached": bool(origin.get("reused"))}
        record["resources"].append(receipt)
        if name is None:
            record.update(input_sha256=receipt["sha256"], input_bytes=len(raw), cached=receipt["cached"])
        return raw, None

    async def run(bundle):
        primary = b""
        kind = program["input"]
        if params is not None:
            if kind != "synthetic" or not isinstance(params, dict):
                return {"status": "invalid_input"}
            try:
                primary = json.dumps(params, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
            except (ValueError, RecursionError, TypeError):
                return {"status": "invalid_input"}
            if len(primary) > MAX_INPUT:
                return {"status": "input_size"}
            kind = "params"
        elif program["url"]:
            primary, error = await download(None, program["url"], program["input"])
            if error:
                return error
        header = {"protocol": PROTOCOL, "output": output, "input": kind, "code_bytes": len(code), "input_bytes": len(primary),
                  "sources": {key: src["input"] for key, src in sources.items()}}
        if bundle is None:
            entry, mount, flags = "/work/worker.py", (WORKER, "/work/worker.py"), []
        else:
            entry, mount, flags = "/work/bundle/worker.py", (bundle, "/work/bundle"), ["--verified-package"]
        sandbox = study_console.sandbox_argv([str(PYTHON), "-I", "-S", "-B", entry, *flags], readonly=mount)
        async with study_console.child_process(sandbox) as child:
            child.stdin.write(json.dumps(header).encode() + b"\n" + code + primary)
            await child.stdin.drain()
            while True:
                try:
                    line = await asyncio.wait_for(child.stdout.readline(), 8)
                except ValueError:  # over the pipe reader's line limit
                    return {"status": "invalid_protocol"}
                if not line:
                    rc = await child.wait()
                    if rc in (-signal.SIGKILL, -signal.SIGXCPU, 128 + signal.SIGKILL, 128 + signal.SIGXCPU):
                        return {"status": "resource_limit"}
                    return {"status": "unavailable"}
                if len(line) > 60_000:
                    return {"status": "invalid_protocol"}
                try:
                    reply = strict_json(line.decode("utf-8"))
                except (ValueError, UnicodeError, RecursionError):
                    return {"status": "invalid_protocol"}
                if not isinstance(reply, dict):
                    return {"status": "invalid_protocol"}
                if "file" in reply:
                    if problem := await files.exchange(reply, child, still_current):
                        return problem
                    continue
                if "fetch" in reply:
                    if reply.keys() != {"fetch"}:
                        return {"status": "invalid_protocol"}
                    name = reply["fetch"]
                    if not isinstance(name, str) or name not in sources or name in used:
                        return {"status": "source_unavailable"}
                    used.add(name)
                    src = sources[name]
                    raw, error = await download(name, src["url"], src["input"])
                    if error:
                        return error
                    child.stdin.write(str(len(raw)).encode() + b"\n" + raw)
                    await child.stdin.drain()
                    continue
                if await asyncio.wait_for(child.wait(), 1) != 0:
                    return {"status": "unavailable"}
                if await child.stdout.read(1):
                    return {"status": "invalid_protocol"}
                return _worker_result(reply, used | ({"data"} if program["url"] else set()), line_count, output)

    try:
        with ExitStack() as resources:
            if example:
                scratch = resources.enter_context(tempfile.TemporaryDirectory(prefix="heather-tool-example-"))
                files = study_files.Files(inputs=inputs, scratch=scratch)
            bundle = None
            if program.get("dependencies"):
                from . import study_dependencies
                bundle = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="heather-verified-package-")))
                check = await study_dependencies.stage(bundle, WORKER)
                if check["status"] != "ok":
                    return {**record, **check}
                record["dependency_check"] = check
                if still_current and not still_current():
                    return {**record, "status": "source_unavailable"}
            async with asyncio.timeout(45):
                result = await run(bundle)
    except TimeoutError:
        result = {"status": "timeout"}
    except (OSError, ValueError, RecursionError, asyncio.IncompleteReadError):
        result = {"status": "unavailable"}
    if (program["input"] == "files" and result["status"] == "ok"
            and not any(r["access"] in ("read", "list") for r in files.receipts.values())):
        result = {"status": "unused_input"}
    if (example and inputs and params is None and result["status"] == "ok"
            and not any(r["access"] == "read" and r["name"] in inputs for r in files.receipts.values())):
        result = {"status": "unused_input"}
    if files.receipts:
        record["files"] = list(files.receipts.values())
    return {**record, "executed_at": clock(), **result}
