"""Parent-side file access for Study. The child can address ordinary data files by basename."""

import asyncio
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
from contextlib import contextmanager

from . import config
from .study_script_worker import MAX_FILE

MAX_TOTAL = 128 * 1024 * 1024
MAX_FILES = 512
MAX_TRANSFER = 64 * 1024 * 1024
SUFFIXES = set(".csv .tsv .json .jsonl .ndjson .txt .dat .bin .xml .xlsx .ods .parquet .arrow .feather "
               ".npy .npz .png .jpg .jpeg .webp .wav".split())
NAME = re.compile(r"[\w-][\w .-]{0,118}\.[A-Za-z0-9]{1,8}")
SENSITIVE = re.compile(r"(?:secret|credential|password|token|\.env(?:\.|$))", re.I)
DIR = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def valid_name(name):
    return (isinstance(name, str) and NAME.fullmatch(name) is not None
            and os.path.splitext(name)[1].lower() in SUFFIXES and not SENSITIVE.search(name)
            and len(name.encode()) <= 240)


@contextmanager
def directory(create, scope=None, *, scratch=None):
    base = scratch if scratch is not None else config.STATE if config.DEV else config.HOME
    fd = os.open(base, os.O_RDONLY | DIR)
    try:
        parts = ("study_data",) if config.DEV else ("tmp", "study_data")
        if scratch is not None:
            parts = ()
        elif scope is not None:
            if not isinstance(scope, str) or not re.fullmatch(r"(?:a[0-9]+-v[0-9]+|message-[0-9]+)", scope):
                raise ValueError("Неверная область результатов.")
            parts = (() if config.DEV else ("tmp",)) + ("assignments", scope, "results")
        for part in parts:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            sub = os.open(part, os.O_RDONLY | DIR, dir_fd=fd)
            os.close(fd)
            fd = sub
        yield fd
    finally:
        os.close(fd)


def regular(st):
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.getuid()


def contents(fd, name):
    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if not regular(st):
        raise PermissionError()
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(handle, "rb") as source:
        opened = os.fstat(source.fileno())
        if not regular(opened) or not os.path.samestat(st, opened):
            raise PermissionError()
        if opened.st_size > MAX_FILE:
            raise OSError(errno.EFBIG, "file size")
        data = source.read(MAX_FILE + 1)
        if len(data) > MAX_FILE:
            raise OSError(errno.EFBIG, "file size")
        return data


def catalog(fd):
    rows = {}
    with os.scandir(fd) as entries:
        for entry in entries:
            if valid_name(entry.name):
                st = entry.stat(follow_symlinks=False)
                if regular(st):
                    rows[entry.name] = st.st_size
                    if len(rows) > MAX_FILES:
                        raise OSError(errno.ENOSPC, "workspace size")
    return rows


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class Files:
    def __init__(self, scope=None, inputs=None, *, scratch=None):
        self.scratch = scratch
        self.scope = scope if scratch is None else None
        self.inputs = inputs or {}
        self.handles = {}
        self.operations = 0
        self.transferred = 0
        self.receipts = {}

    def charge(self, count):
        self.transferred += count
        if self.transferred > MAX_TRANSFER:
            raise OSError(errno.EFBIG, "transfer size")

    def listing(self):
        names = set(self.inputs)
        scopes = (self.scope, None) if self.scope else (None,)
        for scope in scopes:
            try:
                with directory(False, scope, scratch=self.scratch) as fd:
                    names.update(catalog(fd))
            except FileNotFoundError:
                pass
        return sorted(names)

    def open(self, name, mode):
        if not valid_name(name) or mode not in ("r", "r+", "w", "w+", "x", "x+", "a", "a+"):
            raise PermissionError()
        if name in self.inputs and mode != "r":
            raise PermissionError()
        try:
            if name in self.inputs:
                raw = self.inputs[name]
            else:
                try:
                    with directory(False, self.scope, scratch=self.scratch) as fd:
                        raw = contents(fd, name)
                except FileNotFoundError:
                    if not self.scope or mode != "r":
                        raise
                    with directory(False) as fd:
                        raw = contents(fd, name)
        except FileNotFoundError:
            if mode.startswith("r"):
                raise
            raw = None
        if raw is not None and mode.startswith("x"):
            raise FileExistsError()
        previous = digest(raw) if raw is not None else None
        data = raw if raw is not None and mode[0] in "ra" else b""
        self.charge(len(raw) if raw is not None else 0)
        if raw is not None and (mode[0] == "r" or mode == "a+"):
            self.receipts[("read", name, previous)] = {"name": name, "access": "read", "bytes": len(raw), "sha256": previous}
        handle = self.operations
        if mode != "r":
            self.handles[handle] = (name, previous)
        return {"size": len(data), "handle": handle}, data

    def save(self, handle, data):
        name, previous = self.handles.pop(handle)
        with directory(True, self.scope, scratch=self.scratch) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                old = contents(fd, name)
            except FileNotFoundError:
                old = None
            if (digest(old) if old is not None else None) != previous:
                raise OSError(errno.EBUSY, "file changed")
            rows = catalog(fd)
            if (name not in rows and len(rows) >= MAX_FILES
                    or sum(rows.values()) - rows.get(name, 0) + len(data) > MAX_TOTAL):
                raise OSError(errno.ENOSPC, "workspace size")
            temp = ".study-" + secrets.token_hex(16)
            file_fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
            try:
                with os.fdopen(file_fd, "wb") as out:
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
                os.fsync(fd)
            finally:
                try:
                    os.unlink(temp, dir_fd=fd)
                except FileNotFoundError:
                    pass
        saved = digest(data)
        self.receipts[("write", name, saved)] = {"name": name, "access": "write", "bytes": len(data), "sha256": saved}
        if self.scope:
            root = config.STATE if config.DEV else config.HOME / "tmp"
            self.receipts[("write", name, saved)]["path"] = str(root / "assignments" / self.scope / "results" / name)

    async def exchange(self, msg, child, still_current):
        """None on handled requests. A malformed frame terminates the worker."""
        self.operations += 1
        if self.operations > 1024 or self.transferred > MAX_TRANSFER:
            return {"status": "file_limit"}
        if still_current is not None and not still_current():
            return {"status": "file_cancelled"}
        op = msg["file"]
        payload = b""
        try:
            if op == "list" and msg.keys() == {"file"}:
                names = await asyncio.to_thread(self.listing)
                signature = digest(json.dumps(names, ensure_ascii=False).encode())
                self.receipts[("list", signature)] = {"access": "list", "count": len(names), "sha256": signature}
                reply = {"names": names}
            elif op == "open" and msg.keys() == {"file", "name", "mode"}:
                reply, payload = await asyncio.to_thread(self.open, msg["name"], msg["mode"])
            elif op == "save" and msg.keys() == {"file", "handle", "size"}:
                handle, size = msg["handle"], msg["size"]
                if (type(handle) is not int or handle not in self.handles
                        or type(size) is not int or not 0 <= size <= MAX_FILE):
                    return {"status": "invalid_protocol"}
                # Always consume the entire advertised frame before sending another header.
                data = await child.stdout.readexactly(size)
                self.charge(size)
                if still_current is not None and not still_current():
                    return {"status": "file_cancelled"}
                self.save(handle, data)
                reply = {}
            else:
                return {"status": "invalid_protocol"}
        except OSError as exc:
            if isinstance(exc, FileNotFoundError):
                reason = "missing"
            elif isinstance(exc, FileExistsError):
                reason = "exists"
            elif exc.errno in (errno.EFBIG, errno.ENOSPC):
                reason = "limit"
            elif exc.errno in (errno.EBUSY, errno.EWOULDBLOCK):
                reason = "conflict"
            else:
                reason = "denied"
            reply, payload = {"error": reason}, b""
        child.stdin.write(json.dumps(reply, ensure_ascii=False).encode() + b"\n" + payload)
        await child.stdin.drain()
        return None
