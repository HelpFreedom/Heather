"""Child process for numerical Study scripts. Run only inside the Study sandbox."""

import ast
import builtins
import csv
import fnmatch
import glob
import os
import pathlib
import io
import itertools
import json
import math
import statistics
import sys
from contextlib import redirect_stdout
from types import ModuleType


MAX_CODE = 256 * 1024
MAX_SOURCES = 4
MAX_INPUT = 2_000_000
PROTOCOL = 6
MAX_FILE = 16 * 1024 * 1024
SECCOMP_LIBRARY = "/usr/lib/libseccomp.so.2"


def confine():
    """Install the process boundary before reading the authored program or any tables."""
    import ctypes as ct
    import errno
    import importlib
    import mmap
    # These libraries (and their lazy dependencies) must be loaded while /usr is readable.
    for name in ("array", "base64", "binascii", "bisect", "calendar", "cmath", "collections.abc", "copy", "dataclasses",
                 "datetime", "decimal", "enum", "fractions", "functools", "heapq", "operator", "random",
                 "hashlib", "re", "string", "textwrap", "typing", "unicodedata", "encodings.utf_8_sig"):
        importlib.import_module(name)
    # This argv is constructed by the parent after the dependency audit. The staged
    # directory contains only verified source files and native code. No system or
    # user site-packages, startup hooks or .pyc files enter the authored program.
    if sys.argv[1:] == ["--verified-package"]:
        staged = "/work/bundle/site"
        sys.path.append(staged)
        try:
            importlib.import_module("Cryptodome.Hash.keccak")
        finally:
            sys.path.remove(staged)
    import datetime
    datetime.datetime.strptime("2000-01-01", "%Y-%m-%d")

    class Comparison(ct.Structure):
        _fields_ = [("argument", ct.c_uint), ("operation", ct.c_int),
                    ("first", ct.c_uint64), ("second", ct.c_uint64)]

    lib = ct.CDLL(SECCOMP_LIBRARY)
    for name, result, args in (
        ("seccomp_init", ct.c_void_p, [ct.c_uint32]),
        ("seccomp_release", None, [ct.c_void_p]),
        ("seccomp_syscall_resolve_name", ct.c_int, [ct.c_char_p]),
        ("seccomp_rule_add_array", ct.c_int,
         [ct.c_void_p, ct.c_uint32, ct.c_int, ct.c_uint, ct.POINTER(Comparison)]),
        ("seccomp_load", ct.c_int, [ct.c_void_p]),
    ):
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = result, args
    ctx = lib.seccomp_init(0x00050000 | errno.EPERM)  # SCMP_ACT_ERRNO
    if not ctx:
        raise RuntimeError("seccomp_init")

    def allow(name, *rules):
        nr = lib.seccomp_syscall_resolve_name(name.encode("ascii"))
        if nr < 0 or lib.seccomp_rule_add_array(ctx, 0x7fff0000, nr, len(rules),
                                                (Comparison * len(rules))(*rules)) != 0:
            raise RuntimeError("seccomp rule")

    try:
        for name in ("brk", "munmap", "futex", "clock_gettime", "gettimeofday", "getrandom",
                     "getpid", "gettid", "rt_sigaction", "rt_sigprocmask", "rt_sigreturn",
                     "sigaltstack", "close", "exit", "exit_group"):
            allow(name)
        eq, masked_eq = 4, 7  # SCMP_CMP_EQ, SCMP_CMP_MASKED_EQ
        allow("read", Comparison(0, eq, 0, 0))
        for fd in (1, 2):
            allow("write", Comparison(0, eq, fd, 0))
        allow("mmap", Comparison(2, masked_eq, mmap.PROT_EXEC, 0),
              Comparison(3, eq, mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS, 0))
        if lib.seccomp_load(ctx) != 0:
            raise RuntimeError("seccomp_load")
    finally:
        lib.seccomp_release(ctx)


def strict_json(text):
    def reject(value):
        raise ValueError("non-finite number")
    def unique(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("duplicate JSON key")
        return result
    return json.loads(text, parse_constant=reject, object_pairs_hook=unique)


def read_table(raw, kind):
    if kind in ("synthetic", "files"):
        if raw:
            raise ValueError()
        return []
    text = raw.decode("utf-8-sig")
    if kind in ("json", "params"):
        return strict_json(text)
    if kind != "csv":
        raise ValueError()
    header = text.split("\n", 1)[0]
    if not header or len(header) > 8192:
        raise ValueError()
    dialect = csv.Sniffer().sniff(header, delimiters=",;\t") if any(c in header for c in ",;\t") else csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect, strict=True)
    columns = reader.fieldnames or []
    if not columns or len(columns) != len(set(columns)):
        raise ValueError()
    rows = []
    for row in reader:
        if None in row or None in row.values() or len(rows) >= 50000:
            raise ValueError()
        rows.append(row)
    return rows


def numeric_result(value):
    # Bound the complete result before serialising it (also handles cyclic containers).
    stack = [(value, 0)]
    count = 0
    while stack:
        item, depth = stack.pop()
        count += 1
        if count > 128 or depth > 5:
            return False
        if type(item) in (list, tuple, dict):
            if not 0 < len(item) <= 100:
                return False
            if isinstance(item, dict) and any(type(k) is not str or not k.isprintable() or len(k) > 64 for k in item):
                return False
            stack.extend((v, depth + 1) for v in (item.values() if isinstance(item, dict) else item))
        elif not (type(item) is bool or type(item) is int and item.bit_length() <= 256
                  or type(item) is float and math.isfinite(item)):
            return False
    return True


def valid_result(value, output):
    if output == "public_text":
        return type(value) is str and 0 < len(value) <= 2048 and value.isprintable()
    return output == "numeric" and numeric_result(value)


def table_shape(value):
    # Only field names and types go into a repair request. Never send cell values.
    remaining = 32
    def visit(item, depth):
        nonlocal remaining
        remaining -= 1
        if depth == 0 or remaining <= 0:
            return type(item).__name__
        if isinstance(item, list):
            return [visit(item[0], depth - 1)] if item else []
        if isinstance(item, dict):
            return {k: visit(v, depth - 1) for k, v in itertools.islice(item.items(), 6)
                    if 0 < len(k) <= 48 and all(c.isalnum() or c in "_- " for c in k)}
        return type(item).__name__
    return visit(value, 4)


class StudyFile(io.BytesIO):
    def __init__(self, files, handle, name, mode, data):
        super().__init__(data)
        self.files, self.handle, self.name, self.mode = files, handle, name, mode
        self.changed = mode[0] in "wxa"
        if mode[0] == "a":
            self.seek(0, 2)

    def write(self, data):
        if self.mode[0] == "a":
            self.seek(0, 2)
        if self.tell() + len(data) > MAX_FILE:
            raise OSError("file size")
        self.changed = True
        return super().write(data)

    def truncate(self, size=None):
        if (self.tell() if size is None else size) > MAX_FILE:
            raise OSError("file size")
        self.changed = True
        return super().truncate(size)

    def close(self):
        if self.closed:
            return
        try:
            if self.changed:
                data = self.getvalue()
                if len(data) > MAX_FILE:
                    raise OSError("file size")
                self.files.request({"file": "save", "handle": self.handle, "size": len(data)}, data)
        finally:
            super().close()


class Workspace:
    """Python file handles backed by the parent-side data directory."""
    folders = ("", ".", "study_data", "./study_data", "tmp/study_data", "/work/study_data")

    def __init__(self, stream, output):
        self.stream, self.output = stream, output
        self.writers = []
        self.active = True

    def request(self, header, payload=b""):
        if not self.active:
            raise OSError("file session closed")
        self.output.write(json.dumps(header).encode() + b"\n" + payload)
        self.output.flush()
        line = self.stream.readline(512 * 1024)
        if not line.endswith(b"\n"):
            raise OSError("file protocol")
        reply = json.loads(line)
        if error := reply.get("error"):
            errors = {"missing": FileNotFoundError, "exists": FileExistsError, "denied": PermissionError,
                      "conflict": BlockingIOError, "limit": OSError}
            raise errors.get(error, OSError)(error)
        return reply

    def parts(self, path):
        folder, name = os.path.split(os.fsdecode(path))
        if folder not in self.folders or not name or name in (".", ".."):
            raise PermissionError("study_data")
        return folder, name

    def names(self, pattern="*"):
        names = self.request({"file": "list"})["names"]
        return [n for n in names if fnmatch.fnmatchcase(n, pattern)]

    def listdir(self, path="."):
        if os.fsdecode(path).rstrip("/") not in self.folders or os.fsdecode(path) == "/":
            raise PermissionError("study_data")
        return self.names()

    def glob(self, pattern, *, recursive=False, root_dir=None, dir_fd=None, include_hidden=False):
        if dir_fd is not None:
            raise PermissionError("study_data")
        path = os.path.join(root_dir, pattern) if root_dir else pattern
        _, mask = self.parts(path)
        prefix = os.path.dirname(os.fspath(pattern))
        return [os.path.join(prefix, name) for name in self.names(mask)]

    def open(self, file, mode="r", buffering=-1, encoding=None, errors=None, newline=None,
             closefd=True, opener=None):
        _, name = self.parts(file)
        if not closefd or opener is not None:
            raise PermissionError("study_data")
        if (not isinstance(mode, str) or len(set(mode)) != len(mode)
                or set(mode) - set("rwaxbt+") or len(set(mode) & set("rwax")) != 1
                or "b" in mode and "t" in mode):
            raise ValueError("file mode")
        binary = "b" in mode
        if binary and any(v is not None for v in (encoding, errors, newline)) or not binary and buffering == 0:
            raise ValueError("file mode")
        operation = next(c for c in mode if c in "rwax") + ("+" if "+" in mode else "")
        reply = self.request({"file": "open", "name": name, "mode": operation})
        size = reply["size"]
        if not 0 <= size <= MAX_FILE or len(data := self.stream.read(size)) != size:
            raise OSError("file protocol")
        raw = StudyFile(self, reply["handle"], name, operation, data)
        wrapper = io.BufferedRandom if "+" in mode else io.BufferedReader if operation == "r" else io.BufferedWriter
        stream = wrapper(raw)
        file = stream if binary else io.TextIOWrapper(stream, encoding=encoding or "utf-8", errors=errors, newline=newline)
        if operation != "r":
            self.writers = [f for f in self.writers if not f.closed]
            self.writers.append(file)
        return file

    def finish(self):
        for file in self.writers:
            if not file.closed:
                file.close()


def run():
    try:
        confine()
    except (OSError, ImportError, RuntimeError, AttributeError):
        return {"status": "isolation_unavailable"}
    stream, protocol = sys.stdin.buffer, sys.stdout
    header = stream.readline(4097)
    if len(header) > 4096:
        return {"status": "input_size"}
    try:
        spec = json.loads(header)
        output = spec.get("output", "numeric")
        if spec.get("protocol") != PROTOCOL or output not in ("numeric", "public_text"):
            return {"status": "invalid_input"}
        size, kind, primary = spec["code_bytes"], spec["input"], spec["input_bytes"]
        if type(size) is not int or type(primary) is not int or not isinstance(spec["sources"], dict):
            raise ValueError()
    except (TypeError, ValueError, KeyError):
        return {"status": "invalid_input"}
    if not 0 < size <= MAX_CODE or not 0 <= primary <= MAX_INPUT:
        return {"status": "input_size"}
    code = stream.read(size).decode()
    raw = stream.read(primary)
    if len(raw) != primary:
        return {"status": "invalid_data"}
    try:
        tree = ast.parse(code, filename="<study>")
        # Evidence check only. A primary download should be referenced in the calculation.
        # Dynamic access through the execution namespace is also valid.
        if (kind in ("json", "csv") or kind == "params" and raw != b"{}") and not any(
            isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
            and n.id in {"data", "globals", "locals", "vars", "eval", "exec", "__import__"}
            or isinstance(n, ast.Attribute) and n.attr == "data"
            for n in ast.walk(tree)
        ):
            return {"status": "unused_input"}
        program = compile(tree, "<study>", "exec")
    except (SyntaxError, ValueError, RecursionError) as exc:
        return {"status": "syntax", "line": getattr(exc, "lineno", None)}
    try:
        data = read_table(raw, kind)
    except (UnicodeError, ValueError, csv.Error, RecursionError):
        return {"status": "invalid_data"}
    class InvalidTable(Exception):
        pass

    shapes = {"data": table_shape(data)} if kind in ("json", "csv", "params") else {}
    tables = {}
    def fetch(name):
        if not isinstance(name, str) or name not in spec["sources"]:
            raise ValueError("source")
        if name not in tables:
            print(json.dumps({"fetch": name}), file=protocol, flush=True)
            length = int(stream.readline(16))
            if not 0 <= length <= MAX_INPUT:
                raise ValueError("size")
            chunk = stream.read(length)
            if len(chunk) != length:
                raise ValueError("incomplete")
            try:
                tables[name] = read_table(chunk, spec["sources"][name])
                shapes[name] = table_shape(tables[name])
            except (ValueError, csv.Error, RecursionError) as exc:
                raise InvalidTable from exc
        return tables[name]

    original_module = sys.modules["__main__"]
    module = ModuleType("__main__")
    namespace = vars(module)
    workspace = Workspace(stream, protocol.buffer)
    # Path.open/read_text/write_bytes delegate to io.open. Keep kernel file access closed.
    io.open = builtins.open = workspace.open
    os.listdir = workspace.listdir
    glob.glob = workspace.glob
    glob.iglob = lambda *args, **kwargs: iter(workspace.glob(*args, **kwargs))
    namespace.update(__file__="/work/study.py", STUDY_DIR="/work/study_data", open=workspace.open,
                     list_files=workspace.names, data=data, fetch=fetch, mean=statistics.mean, median=statistics.median,
                     stdev=statistics.stdev, sqrt=math.sqrt)
    sys.modules["__main__"] = module
    try:
        with redirect_stdout(sys.stderr):
            exec(program, namespace)
            workspace.finish()
    except InvalidTable:
        return {"status": "invalid_data"}
    except (MemoryError, RecursionError):
        return {"status": "resource_limit"}
    except BaseException as exc:
        status = ("capability_denied" if isinstance(exc, PermissionError) else
                  "module_unavailable" if isinstance(exc, ImportError) else "calculation_error")
        trace = exc.__traceback__
        line = None
        while trace:
            if trace.tb_frame.f_code.co_filename == "<study>":
                line = trace.tb_lineno
            trace = trace.tb_next
        return {"status": status, "error": type(exc).__name__, "line": line, "shapes": shapes}
    finally:
        workspace.active = False
        sys.modules["__main__"] = original_module
    value = namespace.get("result")
    return {"status": "ok", "value": value} if valid_result(value, output) else {"status": "invalid_result"}


if __name__ == "__main__":
    try:
        reply = run()
    except (MemoryError, OverflowError, RecursionError):
        reply = {"status": "resource_limit"}
    print(json.dumps(reply, ensure_ascii=False, allow_nan=False))
