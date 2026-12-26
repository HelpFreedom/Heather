"""Named local key material. The tool returns public encodings, never private bytes."""
import asyncio
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import config

USER_HOME = Path.home()
NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
STORAGE = {"profile": "Закрытый каталог профиля Хизер", "user_data": "Закрытый каталог пользователя вне проекта"}
# Fixed SPKI prefixes include the algorithm/curve OIDs and bit string header.
# Only canonical uncompressed OpenSSL output is accepted.
ALGORITHMS = {
    "ed25519": (("ED25519",), bytes.fromhex("302a300506032b6570032100"), "ed25519_raw", 32),
    "secp256r1": (("EC", "-pkeyopt", "ec_paramgen_curve:prime256v1"),
                  bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d030107034200"), "sec1_uncompressed", 65),
    "secp256k1": (("EC", "-pkeyopt", "ec_paramgen_curve:secp256k1"),
                  bytes.fromhex("3056301006072a8648ce3d020106052b8104000a034200"), "sec1_uncompressed", 65),
}
ERRORS = {
    "invalid_request": "Доступны list, create и public. Для create нужны имя и алгоритм из list.",
    "unknown_name": "Материала с таким именем нет.",
    "algorithm_conflict": "Это имя уже связано с другим алгоритмом. Существующий ключ сохранён.",
    "recovery_needed": "Файлы для этого имени повреждены, расходятся или частично отсутствуют. Сверь резервную копию.",
    "unsafe_store": "Каталог или файл не прошёл проверку владельца, типа и прав доступа.",
    "unavailable": "Локальное хранилище или OpenSSL сейчас недоступны.",
    "busy": "С хранилищем уже работает другой процесс. Повтори запрос.",
}


class MaterialError(Exception):
    pass


@contextmanager
def _directory(root, parts, create=False):
    fd = os.open(root, DIRECTORY)
    try:
        root_stat = os.fstat(fd)
        if root_stat.st_uid != os.getuid() or root_stat.st_mode & 0o022:
            raise MaterialError("unsafe_store")
        for part in parts:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                    os.fsync(fd)
                except FileExistsError:
                    pass
            try:
                child = os.open(part, DIRECTORY, dir_fd=fd)
            except FileNotFoundError:
                yield None
                return
            os.close(fd)
            fd = child
            st = os.fstat(fd)
            forbidden = 0o077 if part == parts[-1] else 0o022
            if st.st_uid != os.getuid() or st.st_mode & forbidden:
                raise MaterialError("unsafe_store")
        yield fd
    finally:
        os.close(fd)


def _read(fd, name):
    if fd is None:
        return None
    try:
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None
    except OSError as err:
        if err.errno in (errno.ELOOP, errno.EISDIR):
            raise MaterialError("unsafe_store") from err
        raise
    try:
        st = os.fstat(handle)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1
                or st.st_mode & 0o077 or st.st_size > 4096):
            raise MaterialError("unsafe_store")
        data = os.read(handle, 4097)
        if len(data) != st.st_size:
            raise MaterialError("unsafe_store")
        return data
    finally:
        os.close(handle)


def _store(fd, name, data):
    # Never overwrite an existing identity, even if two daemon processes race.
    handle = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    with os.fdopen(handle, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.fsync(fd)


def _openssl(args, data, pass_fds=()):
    return subprocess.run(["/usr/bin/openssl", *args], input=data, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, check=True, timeout=8, pass_fds=pass_fds,
                          env={"LC_ALL": "C", "PATH": "/usr/bin"}).stdout


def _public(pem, password, algorithm):
    if not pem.startswith(b"-----BEGIN ENCRYPTED PRIVATE KEY-----\n"):
        raise MaterialError("recovery_needed")
    rfd, wfd = os.pipe()
    try:
        with os.fdopen(wfd, "wb") as writer:
            writer.write(password.encode("ascii") + b"\n")
        # -check validates the private/public pair, including EC's embedded public point.
        data = _openssl(["pkey", "-check", "-passin", f"fd:{rfd}", "-pubout", "-outform", "DER"], pem, (rfd,))
    finally:
        os.close(rfd)
    der = data.removeprefix(b"Key is valid\n")
    _, prefix, encoding, size = ALGORITHMS[algorithm]
    if not der.startswith(prefix) or len(der) != len(prefix) + size:
        raise MaterialError("recovery_needed")
    raw = der[len(prefix):]
    if encoding == "sec1_uncompressed" and raw[0] != 4:
        raise MaterialError("recovery_needed")
    return {"spki_der_hex": der.hex(), "public_key_hex": raw.hex(), "public_key_format": encoding,
            "fingerprint_sha256": hashlib.sha256(der).hexdigest()}


def _generate(key_dir, recovery, name, algorithm):
    password = secrets.token_urlsafe(32)
    pem = _openssl(["genpkey", "-algorithm", *ALGORITHMS[algorithm][0], "-aes-256-cbc", "-pass", "stdin"],
                   password.encode("ascii") + b"\n")
    public = _public(pem, password, algorithm)
    record = {"version": 1, "name": name, "algorithm": algorithm, "password": password,
              "fingerprint_sha256": public["fingerprint_sha256"]}
    _store(recovery, name + ".json", json.dumps(record).encode("ascii"))
    _store(key_dir, name + ".pem", pem)


def _observe(stores, recovery, name, *, summary=False):
    copies = {storage: pem for storage, fd in stores.items() if (pem := _read(fd, name + ".pem")) is not None}
    record = _read(recovery, name + ".json")
    if not copies and record is None:
        return None
    if len(copies) != 1 or record is None:
        raise MaterialError("recovery_needed")
    storage, pem = next(iter(copies.items()))
    try:
        row = json.loads(record)
        algorithm, password, fingerprint = row["algorithm"], row["password"], row["fingerprint_sha256"]
        if (row["version"] != 1 or row["name"] != name or algorithm not in ALGORITHMS
                or not re.fullmatch(r"[A-Za-z0-9_-]{43}", password) or not re.fullmatch("[a-f0-9]{64}", fingerprint)):
            raise ValueError
        result = {"name": name, "algorithm": algorithm, "storage": storage}
        if summary:
            return {**result, "state": "stored"}
        public = _public(pem, password, algorithm)
        if public["fingerprint_sha256"] != fingerprint:
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError, subprocess.CalledProcessError) as err:
        raise MaterialError("recovery_needed") from err
    return {**result, "state": "available", **public}


def _inventory(stores, recovery):
    names = set()
    for fd, suffix in ([(fd, ".pem") for fd in stores.values()] + [(recovery, ".json")]):
        if fd is not None:
            for filename in os.listdir(fd):
                if filename.endswith(suffix) and NAME.fullmatch(name := filename[:-len(suffix)]):
                    names.add(name)
    items = []
    for name in sorted(names):
        try:
            items.append(_observe(stores, recovery, name, summary=True))
        except MaterialError as err:
            items.append({"name": name, "state": str(err)})
    return {"items": items, "storage_options": dict(STORAGE),
            "algorithms": {name: {"public_key_format": fmt, "public_key_bytes": size}
                           for name, (_, _, fmt, size) in ALGORITHMS.items()},
            "public_fields": {"spki_der_hex": "DER SubjectPublicKeyInfo в hex",
                              "fingerprint_sha256": "SHA-256 от байтов DER SubjectPublicKeyInfo, hex",
                              "public_key_hex": "ed25519_raw: 32 байта; sec1_uncompressed: 04 || X || Y, по 32 байта на координату"}}


def _lock(fd, exclusive):
    deadline = time.monotonic() + 4
    flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    while True:
        try:
            fcntl.flock(fd, flags | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise MaterialError("busy")
            time.sleep(0.04)


def _operate(action, name, algorithm, storage):
    create = action == "create"
    suffix = "-dev" if config.DEV else ""
    rpath = (USER_HOME, (".local", "share", "heather-material-recovery" + suffix))
    paths = {"profile": (config.STATE, ("private-material",)),
             "user_data": (USER_HOME, (".local", "share", "heather-private-material" + suffix))}
    with ExitStack() as scope:
        def open_stores():
            return {key: scope.enter_context(_directory(*path)) for key, path in paths.items()}

        recovery = scope.enter_context(_directory(*rpath, create))
        if recovery is not None:
            _lock(recovery, create)
        stores = open_stores()
        if recovery is None and any(fd is not None for fd in stores.values()):
            # A first concurrent create may have begun after the read-only open.
            recovery = scope.enter_context(_directory(*rpath))
            if recovery is not None:
                _lock(recovery, False)
                stores = open_stores()
        if action == "list":
            return _inventory(stores, recovery)
        result = _observe(stores, recovery, name)
        if result is not None:
            if create and result["algorithm"] != algorithm:
                raise MaterialError("algorithm_conflict")
            return result
        if not create:
            raise MaterialError("unknown_name")
        if stores[storage] is None:
            stores[storage] = scope.enter_context(_directory(*paths[storage], True))
        _generate(stores[storage], recovery, name, algorithm)
        # Recover from the two persisted files before any public key leaves the executor.
        return {**_observe(stores, recovery, name), "state": "created"}


async def call(args):
    try:
        if not isinstance(args, dict):
            raise MaterialError("invalid_request")
        action, name, algorithm, storage = (args.get("action"), args.get("name"), args.get("algorithm"),
                                            args.get("storage", "profile"))
        if action not in ("list", "public", "create"):
            raise MaterialError("invalid_request")
        allowed = {"list": {"action"}, "public": {"action", "name"},
                   "create": {"action", "name", "algorithm", "storage"}}[action]
        if (set(args) - allowed or (action != "list" and (not isinstance(name, str) or not NAME.fullmatch(name)))
                or (action == "create" and (not isinstance(algorithm, str) or algorithm not in ALGORITHMS
                                            or not isinstance(storage, str) or storage not in STORAGE))):
            raise MaterialError("invalid_request")
        return {"ok": True, "result": await asyncio.to_thread(_operate, action, name, algorithm, storage)}
    except (MaterialError, OSError, subprocess.SubprocessError) as err:
        code = str(err) if isinstance(err, MaterialError) else "unavailable"
        if isinstance(err, OSError) and err.errno in (errno.ENOTDIR, errno.ELOOP):
            code = "unsafe_store"
        return {"ok": False, "code": code, "result": ERRORS[code]}
