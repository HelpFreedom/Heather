"""Prepare the read-only third-party runtime for an explicitly declared Study script."""
import asyncio
import hashlib
import importlib.machinery
import importlib.metadata
import re
import sys
from pathlib import Path

from . import dependency_audit


PACKAGE = "pycryptodomex"
ENTRY = "Cryptodome.Hash.keccak"
SOURCES = ("Cryptodome/__init__.py", "Cryptodome/Hash/__init__.py", "Cryptodome/Hash/keccak.py",
           "Cryptodome/Util/__init__.py", "Cryptodome/Util/_raw_api.py", "Cryptodome/Util/_file_system.py",
           "Cryptodome/Util/py3compat.py")


def _snapshot(directory, worker, checked):
    root = Path(f"/usr/lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages")
    installed = list(importlib.metadata.Distribution.discover(path=[str(root)], name=PACKAGE))
    if len(installed) != 1 or installed[0].version != checked.get("version"):
        raise ValueError("version")
    integrity = checked.get("local_integrity") or {}
    hashes = integrity.get("files")
    if (integrity.get("status") != "verified" or not isinstance(hashes, dict)
            or integrity.get("source") not in ("pacman_mtree", "wheel_record")):
        raise ValueError("inventory")
    native = next((f"Cryptodome/Hash/_keccak{suffix}" for suffix in importlib.machinery.EXTENSION_SUFFIXES
                   if f"Cryptodome/Hash/_keccak{suffix}" in hashes), "")
    if not native:
        raise ValueError("native library")
    bundle_hash = hashlib.sha256()
    for name in (*SOURCES, native):
        source = root / name
        expected = hashes.get(name)
        if source.resolve(strict=True) != source or not re.fullmatch(r"[a-f0-9]{64}", str(expected)):
            raise ValueError("inventory")
        with source.open("rb") as f:
            content = f.read(2_000_001)
        if len(content) > 2_000_000 or hashlib.sha256(content).hexdigest() != expected:
            raise ValueError("changed file")
        dest = directory / "site" / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_bytes(content)
        bundle_hash.update(f"{name} {expected}\n".encode("ascii"))
    (directory / "worker.py").write_bytes(worker.read_bytes())
    return bundle_hash.hexdigest()


async def stage(directory, worker):
    """Only the trusted controller calls this, never the authored program."""
    unknown = {"status": "dependency_unverified"}
    try:
        async with asyncio.timeout(35):
            reply = await dependency_audit.call({"action": "installed", "name": ENTRY})
        result = reply.get("result") if isinstance(reply, dict) else None
        if isinstance(result, dict) and result.get("status") == "blocked":
            return {"status": "dependency_blocked"}
        if (not isinstance(result, dict) or reply.get("ok") is not True
                or result.get("status") != "no_known_findings" or result.get("name") != PACKAGE):
            return unknown
        copy = asyncio.create_task(asyncio.to_thread(_snapshot, directory, worker, result))
        try:
            digest = await asyncio.shield(copy)
        except asyncio.CancelledError:
            await asyncio.gather(copy, return_exceptions=True)
            raise
        return {"status": "ok", "name": PACKAGE, "version": result["version"], "bundle_sha256": digest}
    except (OSError, ValueError, KeyError, TypeError, TimeoutError):
        return unknown
