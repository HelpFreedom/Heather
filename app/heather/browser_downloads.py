"""Verified task-owned Firefox artifacts. Both the receipt and the bytes survive a daemon restart."""
import base64
import csv
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from contextlib import contextmanager

from . import config

MAX_BYTES = 8 * 1024 * 1024
CHUNK = 192 * 1024
ID = re.compile(r"[0-9a-f]{32}")
SCOPE = re.compile(r"[a-zA-Z0-9_-]{1,80}")
FORMATS = {"csv", "tsv", "json", "txt", "pdf"}
DIR_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class InvalidDownload(ValueError):
    pass


def parse_file(data, fmt):
    if not data or len(data) > MAX_BYTES:
        raise InvalidDownload("size")
    if re.match(rb"\s*(?:<!doctype\s+html\b|<html\b|<head\b|<body\b|<form\b)", data.lstrip(b"\xef\xbb\xbf"), re.I):
        raise InvalidDownload("html_instead_of_document")
    if fmt == "pdf":
        if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
            raise InvalidDownload("invalid_format")
        if not all(shutil.which(tool) for tool in ("pdftotext", "bwrap", "prlimit")):
            raise InvalidDownload("pdf_reader_unavailable")
        command = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--ro-bind", "/usr", "/usr",
                   "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib", "/lib64", "--tmpfs", "/tmp",
                   "--dev", "/dev", "--chdir", "/tmp", "--clearenv", "--setenv", "PATH", "/usr/bin",
                   "/usr/bin/prlimit", "--cpu=5", "--as=536870912", "--fsize=2097152", "--",
                   "/usr/bin/pdftotext", "-l", "3", "-nopgbrk", "-", "-"]
        with tempfile.TemporaryFile() as out:
            try:
                result = subprocess.run(command, input=data, stdout=out, stderr=subprocess.DEVNULL, timeout=8)
            except (OSError, subprocess.TimeoutExpired) as err:
                raise InvalidDownload("pdf_reader_unavailable") from err
            if result.returncode:
                raise InvalidDownload("pdf_unreadable")
            out.seek(0)
            return {"preview": out.read(2400).decode("utf-8", "replace").strip()[:600]}
    try:
        text = data.decode("utf-8-sig")
        if "\x00" in text or not text.strip():
            raise ValueError()
        if fmt == "json":
            value = json.loads(text, parse_constant=_reject_constant)
            return {"type": type(value).__name__, "preview": text[:600]}
        if fmt in ("csv", "tsv"):
            dialect = csv.Sniffer().sniff(text.splitlines()[0][:8192], delimiters="\t" if fmt == "tsv" else ",;\t")
            reader = csv.reader(io.StringIO(text, newline=""), dialect, strict=True)
            header = next(reader)
            if len(header) < 2 or not all(cell.strip() for cell in header):
                raise ValueError()
            count = 0
            preview = []
            for row in reader:
                if not row:
                    continue
                if len(row) != len(header):
                    raise ValueError()
                count += 1
                if len(preview) < 2:
                    preview.append([cell[:120] for cell in row[:8]])
            return {"columns": [col[:80] for col in header[:16]], "rows": count, "sample": preview}
        if fmt == "txt" and not re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f]", text):
            return {"preview": text[:600]}
    except (UnicodeError, ValueError, StopIteration, csv.Error, RecursionError):
        pass
    raise InvalidDownload("invalid_format")


def _reject_constant(value):
    raise ValueError(value)


@contextmanager
def task_dir(scope, *, receipts=False):
    if not isinstance(scope, str) or not SCOPE.fullmatch(scope):
        raise InvalidDownload("missing_assignment")
    root = config.STATE if receipts or config.DEV else config.HOME
    fd = os.open(root, DIR_FLAGS)
    try:
        path = root
        parts = ("download-receipts", scope) if receipts else ("tmp", "assignments", scope, "downloads")
        for part in parts:
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            path = path / part
        yield fd, path
    finally:
        os.close(fd)


def _read(fd, name, limit):
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(handle, "rb") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1 or st.st_size > limit:
            raise InvalidDownload("unsafe_file")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise InvalidDownload("size")
    return data


def _write(fd, name, data):
    temp = ".pending-" + uuid.uuid4().hex
    handle = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(temp, dir_fd=fd)
        except FileNotFoundError:
            pass


def persist(scope, row, data=None):
    if data is not None:
        with task_dir(scope) as (fd, _):
            _write(fd, row["id"] + "." + row["format"], data)
    with task_dir(scope, receipts=True) as (fd, _):
        _write(fd, row["id"] + ".receipt", json.dumps(row, ensure_ascii=False).encode())


def _stored(scope, transfer):
    if not isinstance(transfer, str) or not ID.fullmatch(transfer):
        raise InvalidDownload("unknown_transfer")
    with task_dir(scope, receipts=True) as (fd, _):
        try:
            row = json.loads(_read(fd, transfer + ".receipt", 32768))
        except FileNotFoundError:
            return None
        if not isinstance(row, dict) or row.get("id") != transfer or row.get("format") not in FORMATS:
            raise InvalidDownload("invalid_receipt")
    return row


def read_artifact(scope, transfer):
    """Read exactly the attested bytes via the task directory. The returned buffer is the one checked."""
    row = _stored(scope, transfer)
    if not row or row.get("state") != "complete":
        raise InvalidDownload("artifact_not_ready")
    with task_dir(scope) as (fd, path):
        name = transfer + "." + row["format"]
        try:
            data = _read(fd, name, MAX_BYTES)
        except FileNotFoundError as err:
            raise InvalidDownload("artifact_missing") from err
        if hashlib.sha256(data).hexdigest() != row.get("sha256"):
            raise InvalidDownload("artifact_changed")
        return {key: row[key] for key in ("id", "format", "state", "sha256", "bytes", "content") if key in row} | {
            "path": str(path / name)}, data


def receipt(scope, transfer):
    row = _stored(scope, transfer)
    return read_artifact(scope, transfer)[0] if row and row.get("state") == "complete" else row


def id_for(scope, spec):
    if not isinstance(spec.get("format"), str) or spec["format"] not in FORMATS or not isinstance(scope, str) or not SCOPE.fullmatch(scope):
        raise InvalidDownload("invalid_format_or_assignment")
    key = json.dumps([scope, spec], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(key.encode()).hexdigest()[:32]


async def receive(send, row):
    size = None
    buf = bytearray()
    while size is None or len(buf) < size:
        reply = await send("download_chunk", {"transfer": row["id"], "offset": len(buf), "_workspace": row.get("profile") == "work"}, 6)
        if reply.get("ok") is not True:
            error = (reply.get("error") or {}).get("code")
            if error == "transfer_lost":
                raise InvalidDownload("interrupted")
            if error in ("html_instead_of_document", "size", "invalid_format", "http_denied", "http_error",
                         "http_auth_required", "http_forbidden", "http_rate_limited", "http_server_error", "unsafe_target",
                         "document_changed", "network_error", "timeout", "address_unverified"):
                raise InvalidDownload(error)
            # Disconnection is inconclusive: another status check may still find the same transfer.
            return row
        result = reply.get("result") or {}
        if result.get("state") == "fetching":
            return row
        length = result.get("size")
        if type(length) is not int or not 0 < length <= MAX_BYTES or size is not None and length != size:
            raise InvalidDownload("size")
        size = length
        encoded = result.get("data")
        if not isinstance(encoded, str) or len(encoded) > 4 * ((CHUNK + 2) // 3) or result.get("offset") != len(buf):
            raise InvalidDownload("invalid_chunk")
        try:
            chunk = base64.b64decode(encoded, validate=True)
        except ValueError as err:
            raise InvalidDownload("invalid_chunk") from err
        if not 0 < len(chunk) <= min(CHUNK, size - len(buf)):
            raise InvalidDownload("invalid_chunk")
        buf.extend(chunk)
    return bytes(buf)
