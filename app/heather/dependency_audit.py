"""Read-only release, advisory and installed-file checks. No package code is loaded."""
import asyncio
import base64
import gzip
import hashlib
import http.client
import importlib.machinery
import importlib.metadata as metadata
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import threading
import time
from urllib.parse import quote, urlsplit

from . import browser_downloads as files, config

TTL = 3600
LIMIT = 8
PUBLIC_IMPORTS = {"Cryptodome": "pycryptodomex", "Crypto": "pycryptodome", "PIL": "pillow",
                  "yaml": "pyyaml", "requests": "requests", "numpy": "numpy", "packaging": "packaging"}
PYNAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,125}[A-Za-z0-9])?")
NPMNAME = re.compile(r"(?:@[a-z0-9][a-z0-9._-]{0,60}/)?[a-z0-9][a-z0-9._-]{0,100}")
PYVERSION = re.compile(r"(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc)[0-9]+)?(?:\.post[0-9]+)?(?:\.dev[0-9]+)?")
NPMVERSION = re.compile(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?")
HEX = re.compile(r"[a-f0-9]+")
HOSTS = {"api.osv.dev", "pypi.org", "registry.npmjs.org"}
SLOTS = threading.BoundedSemaphore(3)


class Unverified(ValueError):
    pass


def _name(eco, name):
    if eco not in ("PyPI", "npm") or not isinstance(name, str) or not (PYNAME if eco == "PyPI" else NPMNAME).fullmatch(name):
        raise ValueError("invalid_package_name")
    return re.sub(r"[-_.]+", "-", name).lower() if eco == "PyPI" else name


def _version(eco, version):
    if (not isinstance(version, str) or len(version) > 60 or not version.isascii()
            or not (PYVERSION if eco == "PyPI" else NPMVERSION).fullmatch(version)):
        raise ValueError("exact_public_version_required")
    return version


def _json(host, path, payload, deadline):
    if host not in HOSTS:
        raise Unverified("untrusted_endpoint")
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
        raise Unverified("endpoint_address_unverified")
    left = min(7.0, deadline - time.monotonic())
    if left <= 0:
        raise Unverified("timeout")
    conn = http.client.HTTPSConnection(host, timeout=left)
    # Keep TLS hostname verification and SNI for the fixed registry. Pin the validated IP for this request.
    ip = next((row[4][0] for row in addresses if row[0] == socket.AF_INET), addresses[0][4][0])
    conn._create_connection = lambda unused, timeout, source: socket.create_connection((ip, 443), timeout, source)
    try:
        body = json.dumps(payload).encode() if payload is not None else None
        conn.request("POST" if body else "GET", path, body, {"Accept": "application/json",
                     "Content-Type": "application/json", "User-Agent": "Heather-dependency-audit/1"})
        reply = conn.getresponse()
        if reply.status != 200 or reply.headers.get_content_type() != "application/json":
            raise Unverified("endpoint_http_" + str(reply.status))
        data = bytearray()
        while len(data) <= 4 * 1024**2:
            if time.monotonic() >= deadline:
                raise Unverified("timeout")
            chunk = reply.read1(64 * 1024)
            if not chunk:
                result = json.loads(data)
                if not isinstance(result, dict):
                    break
                return result
            data.extend(chunk)
        raise Unverified("invalid_metadata")
    finally:
        conn.close()


def _safe_url(value, host):
    if not isinstance(value, str):
        return False
    parsed = urlsplit(value)
    return parsed.scheme == "https" and parsed.netloc == host and not parsed.query and not parsed.fragment


def _pypi(data, name, version):
    info = data["info"]
    if _name("PyPI", info["name"]) != name or info["version"] != version:
        raise Unverified("release_mismatch")
    hashes, revoked = {}, False
    if not isinstance(data["urls"], list):
        raise Unverified("invalid_artifacts")
    for art in data["urls"]:
        if not isinstance(art.get("yanked"), bool):
            raise Unverified("invalid_artifacts")
        if art["yanked"]:
            revoked = True
            continue
        digest = art["digests"]["sha256"]
        if (not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest) or
                not _safe_url(art["url"], "files.pythonhosted.org")):
            raise Unverified("artifact_origin_or_hash_unverified")
        hashes[digest] = art["packagetype"]
    issues = ["release_yanked"] if info.get("yanked") or (not hashes and revoked) else []
    # Untrusted descriptions, filenames, reasons and project-supplied URLs never enter the prompt.
    requirements = [] if info["requires_dist"] is None else info["requires_dist"]
    if not isinstance(requirements, list):
        raise Unverified("invalid_dependencies")
    deps = []
    for req in requirements:
        if not isinstance(req, str):
            raise Unverified("invalid_dependencies")
        if re.fullmatch(r'[^;]+;\s*extra\s*==\s*["\'][^"\']+["\']\s*', req):
            continue  # This API audits the base distribution without selected extras.
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)\s*(.*?)\s*", req)
        deps.append((match[1], match[2]) if match and not match[2].startswith("://") else (None, None))
    advisories = data.get("vulnerabilities", [])
    if not isinstance(advisories, list) or any(not isinstance(v, dict) for v in advisories):
        raise Unverified("invalid_advisories")
    if any(isinstance(v, dict) and not v.get("withdrawn") for v in advisories):
        issues.append("pypi_advisory")
    return hashes, deps, issues


def _npm(data, name, version):
    if data["name"] != name or data["version"] != version:
        raise Unverified("release_mismatch")
    sha = data["dist"]["integrity"]
    if (not isinstance(sha, str) or not sha.startswith("sha512-")
            or not _safe_url(data["dist"]["tarball"], "registry.npmjs.org")):
        raise Unverified("artifact_origin_or_hash_unverified")
    digest = base64.b64decode(sha[7:], validate=True)
    if len(digest) != 64:
        raise Unverified("artifact_origin_or_hash_unverified")
    deps = {}
    for group in ("dependencies", "optionalDependencies", "peerDependencies"):
        declarations = data.get(group, {})
        if not isinstance(declarations, dict) or any(not isinstance(v, str) for v in declarations.values()):
            raise Unverified("invalid_dependencies")
        deps.update(declarations)
    if data.get("bundleDependencies") or data.get("bundledDependencies"):
        deps["<bundled>"] = "unverified"
    issues = ["release_deprecated"] if data.get("deprecated") else []
    if set(data.get("scripts", {})) & {"preinstall", "install", "postinstall", "prepare"}:
        issues.append("install_script_review_required")
    return {digest.hex(): "tarball"}, list(deps.items()), issues


def _advisories(data):
    if set(data) - {"vulns", "next_page_token"} or not isinstance(data.get("vulns", []), list):
        raise Unverified("invalid_advisories")
    ids = []
    for row in data.get("vulns", []):
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise Unverified("invalid_advisories")
        if not row.get("withdrawn"):
            ids.append(row["id"] if re.fullmatch("[a-zA-Z0-9.:_-]{1,100}", row["id"]) else "reported")
    if data.get("next_page_token") and not ids:
        raise Unverified("advisories_incomplete")
    return ids[:16]


def _remote(eco, name, version, deadline):
    row = {"name": name, "version": version, "checked_at": int(time.time()), "issues": [], "unknown": [],
           "hashes": {}, "dependencies": [], "advisories": [], "registry": "unavailable", "osv": "unavailable"}
    errors = (OSError, ValueError, http.client.HTTPException, KeyError, TypeError, AttributeError, RecursionError)
    try:
        if eco == "PyPI":
            data = _json("pypi.org", f"/pypi/{quote(name)}/{quote(version)}/json", None, deadline)
            hashes, deps, issues = _pypi(data, name, version)
        else:
            data = _json("registry.npmjs.org", "/" + quote(name, safe="@") + "/" + quote(version), None, deadline)
            hashes, deps, issues = _npm(data, name, version)
        if len(hashes) > 2048 or len(deps) > 256:
            raise Unverified("metadata_limit")
        row.update(registry="verified", hashes=hashes, dependencies=deps)
        for issue in issues:
            row["unknown" if issue == "install_script_review_required" else "issues"].append(issue)
        if not hashes:
            row["unknown"].append("missing_distribution")
    except errors as err:
        row["unknown"].append(str(err) if isinstance(err, Unverified) else "registry_unavailable")
    try:
        data = _json("api.osv.dev", "/v1/query", {"package": {"ecosystem": eco, "name": name}, "version": version}, deadline)
        row["advisories"] = _advisories(data)
        row["osv"] = "queried"
        if row["advisories"]:
            row["issues"].append("known_advisory")
    except errors as err:
        row["unknown"].append(str(err) if isinstance(err, Unverified) else "osv_unavailable")
    return row

# Only these verified files are returned to the executor that stages a minimal read-only import tree.
KECCAK_FILES = {"Cryptodome/__init__.py", "Cryptodome/Hash/__init__.py", "Cryptodome/Hash/keccak.py",
                "Cryptodome/Util/__init__.py", "Cryptodome/Util/_raw_api.py", "Cryptodome/Util/_file_system.py",
                "Cryptodome/Util/py3compat.py"}


def _pacman_manifest(base, meta):
    if not base.is_relative_to("/usr/lib") or not Path("/usr/bin/pacman").is_file():
        return None
    env = {"LC_ALL": "C", "PATH": "/usr/bin"}
    owner = subprocess.run(["/usr/bin/pacman", "-Qqo", "--", str(meta)], env=env, capture_output=True, timeout=4)
    if owner.returncode:
        return None
    package = owner.stdout.decode("ascii").strip()
    if not re.fullmatch("[a-z0-9][a-z0-9+_.-]{0,200}", package):
        raise Unverified("pacman_owner_unknown")
    installed = subprocess.run(["/usr/bin/pacman", "-Q", "--", package], env=env, capture_output=True, timeout=4)
    pair = installed.stdout.decode("ascii").strip().split()
    if installed.returncode or len(pair) != 2 or pair[0] != package or not re.fullmatch("[A-Za-z0-9_+.:~-]+", pair[1]):
        raise Unverified("pacman_owner_unknown")
    path = Path("/var/lib/pacman/local") / "-".join(pair) / "mtree"
    st = path.stat()
    if path != path.resolve() or not stat.S_ISREG(st.st_mode) or st.st_mode & 0o022 or st.st_uid != os.stat("/").st_uid:
        raise Unverified("pacman_manifest_untrusted")
    with gzip.open(path, "rb") as stream:
        data = stream.read(8 * 1024**2 + 1)
    if len(data) > 8 * 1024**2:
        raise Unverified("manifest_limit")
    prefix = "." + str(base) + "/"
    expected = {}
    for line in data.decode("utf-8").splitlines():
        if line.startswith(prefix):
            relative, *attrs = line[len(prefix):].split()
            fields = dict(v.split("=", 1) for v in attrs if "=" in v)
            if fields.get("type", "file") == "dir":
                continue
            if not re.fullmatch("[a-f0-9]{64}", fields.get("sha256digest", "")):
                raise Unverified("incomplete_local_manifest")
            expected[relative] = ("sha256", fields["sha256digest"])
    if not expected:
        raise Unverified("incomplete_local_manifest")
    return expected


def _record_manifest(dist):
    expected = {}
    for item in dist.files or []:
        name = str(item)
        if not item.hash:
            if not name.endswith(".dist-info/RECORD"):
                raise Unverified("incomplete_record")
            continue
        if item.hash.mode not in ("sha256", "sha384", "sha512"):
            raise Unverified("unsupported_record_algorithm")
        raw = item.hash.value
        expected[name] = (item.hash.mode, base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True).hex())
    if not expected:
        raise Unverified("missing_record")
    return expected


def _installed(module, deadline):
    if (not isinstance(module, str) or len(module) > 128
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*", module)):
        raise ValueError("invalid_import_name")
    top = module.split(".")[0]
    candidates = metadata.packages_distributions().get(top, [])
    if len(candidates) != 1:
        raise Unverified("missing_or_ambiguous_distribution")
    dist = metadata.distribution(candidates[0])
    name = _name("PyPI", dist.metadata["Name"])
    version = _version("PyPI", dist.version)
    if dist.read_text("direct_url.json") is not None:
        raise Unverified("local_or_direct_url_distribution")
    base = Path(dist.locate_file("")).resolve()
    entries = dist.files or []
    meta = next((base / str(f) for f in entries if str(f).endswith(".dist-info/METADATA")), None)
    if meta is None:
        # Some ALPM builds carry dist-info but omit the wheel's RECORD entirely.
        metadata_dirs = [p for p in base.glob("*.dist-info") if p.name.endswith("-" + version + ".dist-info")
                         and re.sub(r"[-_.]+", "-", p.name[:-len("-" + version + ".dist-info")]).lower() == name]
        if len(metadata_dirs) == 1:
            meta = metadata_dirs[0] / "METADATA"
    if meta is None or not meta.is_relative_to(base) or meta != meta.resolve():
        raise Unverified("missing_distribution_metadata")
    parts, paths, spec = [], None, None
    for part in module.split("."):
        parts.append(part)
        spec = importlib.machinery.PathFinder.find_spec(".".join(parts), paths)
        if not spec or not spec.origin or not Path(spec.origin).is_relative_to(base):
            raise Unverified("unverified_import_location")
        paths = spec.submodule_search_locations
    origin = Path(spec.origin).relative_to(base).as_posix()
    expected = _pacman_manifest(base, meta)
    source = "pacman_mtree" if expected is not None else "wheel_record"
    if expected is None:
        expected = _record_manifest(dist)
    if origin not in expected or len(expected) > 5000:
        raise Unverified("local_manifest_coverage")
    integrity = {"source": source, "status": "verified", "files_checked": 0, "bytes_checked": 0, "native_files": 0, "files": {}}
    for relative, (algo, digest) in expected.items():
        path = base / relative
        if not path.is_relative_to(base) or path != path.resolve() or ".." in path.parts:
            raise Unverified("unsafe_manifest_path")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            integrity["status"] = "mismatch"
            break
        with os.fdopen(fd, "rb") as fp:
            st = os.fstat(fp.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise Unverified("unsafe_manifest_path")
            if st.st_size + integrity["bytes_checked"] > 192 * 1024**2 or time.monotonic() > deadline:
                raise Unverified("local_integrity_budget")
            h, sha = hashlib.new(algo), hashlib.sha256()
            while chunk := fp.read(131072):
                integrity["bytes_checked"] += len(chunk)
                if integrity["bytes_checked"] > 192 * 1024**2 or time.monotonic() > deadline:
                    raise Unverified("local_integrity_budget")
                h.update(chunk)
                if algo != "sha256":
                    sha.update(chunk)
            if h.hexdigest() != digest or os.fstat(fp.fileno()).st_ctime_ns != st.st_ctime_ns:
                integrity["status"] = "mismatch"
                break
            integrity["files_checked"] += 1
            if path.suffix in {".so", ".pyd", ".dll", ".dylib"}:
                integrity["native_files"] += 1
            if relative in KECCAK_FILES or re.fullmatch(r"Cryptodome/Hash/_keccak[.a-zA-Z0-9_-]*\.so", relative):
                integrity["files"][relative] = digest if algo == "sha256" else sha.hexdigest()
    module_dir = base / top
    if module_dir.is_dir() and integrity["status"] == "verified":
        count = 0
        for child in module_dir.rglob("*"):
            count += 1
            if count > 8000 or time.monotonic() >= deadline:
                raise Unverified("local_integrity_budget")
            if (child.suffix in {".so", ".py", ".pyc", ".pyd"} or child.is_symlink()) and child.relative_to(base).as_posix() not in expected:
                integrity["status"] = "mismatch"
                break
    return name, version, integrity, dist.requires or []


def _cache_key(eco, name, version, kind):
    return hashlib.sha256(json.dumps([2, eco, name, version, kind]).encode()).hexdigest() + ".json"


def _cache(key, value=None):
    try:
        parent = os.open(config.RUNTIME, files.DIR_FLAGS)
        try:
            meta = os.fstat(parent)
            if meta.st_uid != os.getuid() or meta.st_mode & 0o077:
                return None
            if value is not None:
                try:
                    os.mkdir("dependency-audits", 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
            fd = os.open("dependency-audits", files.DIR_FLAGS, dir_fd=parent)
        finally:
            os.close(parent)
        try:
            st = os.fstat(fd)
            if st.st_uid != os.getuid() or st.st_mode & 0o077:
                return None
            if value is None:
                handle = os.open(key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                with os.fdopen(handle, "rb") as fp:
                    meta = os.fstat(fp.fileno())
                    if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_mode & 0o077
                            or meta.st_uid != os.getuid() or meta.st_size > 1024**2):
                        return None
                    envelope = json.loads(fp.read(1024**2 + 1))
                if not isinstance(envelope, dict) or envelope.get("key") != key:
                    return None
                row = envelope["result"]
                stamp = row.get("checked_at") if isinstance(row, dict) else None
                if (type(stamp) in (float,int) and math.isfinite(stamp)
                        and 0 <= time.time() - stamp < TTL):
                    return row
            else:
                # Bound the short-lived cache even if the caller repeatedly requests unrelated packages.
                with os.scandir(fd) as items:
                    old = sorted((p.stat(follow_symlinks=False).st_mtime, p.name) for p in items
                                 if re.fullmatch(r"[0-9a-f]{64}\.json", p.name))
                for _, filename in old[:max(0, len(old) - 127)]:
                    try:
                        os.unlink(filename, dir_fd=fd)
                    except FileNotFoundError:
                        pass
                files._write(fd, key, json.dumps({"key": key, "result": value}).encode())
        finally:
            os.close(fd)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        pass
    return None


def cached_artifact(ecosystem, name, version, algorithm, digest):
    """Fresh locally recorded full dependency check bound to the registry's exact archive digest."""
    try:
        name, version = _name(ecosystem, name), _version(ecosystem, version)
    except ValueError:
        return False
    if algorithm != ("sha256" if ecosystem == "PyPI" else "sha512") or not isinstance(digest, str):
        return False
    receipt = _cache(_cache_key(ecosystem, name, version, "receipt"))
    if (not receipt or receipt.get("status") != "no_known_findings" or
            (receipt.get("ecosystem"), receipt.get("name"), receipt.get("version")) != (ecosystem, name, version)
            or not isinstance(receipt.get("hashes"), dict)):
        return False
    # Source builds and arbitrary lifecycle hooks require their own review.
    return receipt["hashes"].get(digest) == ("bdist_wheel" if ecosystem == "PyPI" else "tarball")


def _matches(eco, spec, version):
    if not isinstance(spec, str):
        return False
    if not spec or spec == version or eco == "PyPI" and spec == "==" + version:
        return True
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,7}", version) or eco != "PyPI":
        return False
    def numeric(text):
        parts = tuple(map(int, text.split(".")))
        return parts + (0,) * (8 - len(parts))
    installed = numeric(version)
    for part in spec.strip("() ").split(","):
        match = re.fullmatch(r"\s*(==|!=|>=|<=|>|<)\s*([0-9]+(?:\.[0-9]+){0,7})\s*", part)
        if not match:
            return False
        bound = numeric(match[2])
        if not {"==": installed == bound, "!=": installed != bound, ">=": installed >= bound,
                "<=": installed <= bound, ">": installed > bound, "<": installed < bound}[match[1]]:
            return False
    return True


def _missing_declarations(unresolved, pins, eco):
    found = []
    for name, spec in sorted(unresolved):
        if name == "?":
            continue
        item = {"name": name, "reason": "pin_required" if name not in pins else "pin_or_condition_unverified"}
        # Only reproducible numeric comparisons can be echoed. Markers and direct URLs may contain private data.
        if len(spec) <= 80:
            op = r"(?:<=|>=|==|!=|~=|<|>)?" if eco == "PyPI" else r"(?:<=|>=|=|<|>|~|\^)?"
            term = op + r" *[0-9]{1,9}(?:\.[0-9]{1,9}){0,7}"
            if re.fullmatch(term + r"(?: *, *" + term + r"){0,4}", spec):
                item["constraint"] = spec.replace(" ", "")
        if item not in found:
            found.append(item)
        if len(found) == LIMIT:
            break
    return found


def _audit(args):
    if (not isinstance(args, dict) or set(args) - {"action", "ecosystem", "name", "version", "public", "offline", "dependencies"}
            or any(k in args and not isinstance(args[k], bool) for k in ("public", "offline"))):
        raise ValueError("invalid_arguments")
    action = args.get("action", "check")
    if action not in ("check", "installed"):
        raise ValueError("invalid_action")
    deadline = time.monotonic() + 30
    eco = "PyPI" if action == "installed" else args.get("ecosystem")
    result = {"ecosystem": eco, "status": "unverified", "reasons": [], "checks": [], "offline": args.get("offline", False),
              "coverage": {"examined": 0, "unresolved": 0}, "checked_at": int(time.time())}
    public = args.get("public")
    local_deps = []
    if action == "installed":
        if "ecosystem" in args and args["ecosystem"] != "PyPI":
            raise ValueError("invalid_ecosystem")
        module = args.get("name")
        try:
            name, version, integrity, local_deps = _installed(module, deadline)
        except (OSError, Unverified, subprocess.SubprocessError, metadata.PackageNotFoundError) as err:
            result["reasons"] = [str(err) if isinstance(err, Unverified) else "local_metadata_unavailable"]
            return result
        result.update(name=name, version=version, local_integrity=integrity)
        if integrity["status"] != "verified" or "version" in args and args["version"] != version:
            result.update(status="blocked", reasons=["installed_integrity_or_version_mismatch"])
            return result
        if public is None:
            public = PUBLIC_IMPORTS.get(module.partition(".")[0]) == name
    else:
        name, version = _name(eco, args.get("name")), _version(eco, args.get("version"))
        result.update(name=name, version=version)
    if not public:
        result["reasons"].append("public_identity_not_confirmed")
        return result
    extras = args.get("dependencies", [])
    if not isinstance(extras, list) or len(extras) > LIMIT:
        raise ValueError("too_many_dependency_pins")
    pins = {name: version}
    for dep in extras:
        if not isinstance(dep, dict) or set(dep) != {"name", "version", "public"} or dep["public"] is not True:
            raise ValueError("explicit_public_dependency_pin_required")
        dependency = _name(eco, dep["name"])
        value = _version(eco, dep["version"])
        if pins.setdefault(dependency, value) != value:
            raise ValueError("conflicting_pins")
    queue = [name]
    visited = set()
    unresolved = set()
    blocked = set()
    unknown = set()
    local = result.get("local_integrity") or {}
    if local.get("source") == "wheel_record":
        # A distribution can ship a matching RECORD for any private rebuild, including pure Python code.
        unknown.add("native_origin_unverified" if local.get("native_files") else "installed_origin_unverified")
    primary = None
    while queue:
        key = queue.pop(0)
        if key in visited:
            continue
        visited.add(key)
        cache_key = _cache_key(eco, key, pins[key], "remote")
        row = _cache(cache_key)
        from_cache = row is not None
        if row is None:
            if result["offline"] or time.monotonic() >= deadline:
                unknown.add("offline_cache_miss" if result["offline"] else "timeout")
                continue
            row = _remote(eco, key, pins[key], deadline)
            if not row["unknown"]:
                _cache(cache_key, row)
        if key == name:
            primary = row
        result["checked_at"] = min(row["checked_at"], result["checked_at"])
        result["checks"].append({"name": key, "version": pins[key], "registry": row["registry"], "osv": row["osv"],
                                 "advisories": row["advisories"], "artifact_count": len(row["hashes"]),
                                 "example_digests": list(row["hashes"])[:3], "cached": from_cache,
                                 "checked_at": row["checked_at"], "issues": row["issues"], "unknown": row["unknown"]})
        blocked.update(row["issues"])
        unknown.update(row["unknown"])
        deps = list(row["dependencies"])
        if key == name and local_deps:
            # Local distributor adjustments are additional requirements, never evidence for skipping upstream ones.
            extra_deps = _pypi({"info": {"name": key, "version": pins[key], "requires_dist": local_deps},
                                "urls": []}, key, pins[key])[1]
            deps.extend(extra_deps)
        for dep, spec in deps:
            try:
                dep = _name(eco, dep)
            except ValueError:
                unresolved.add(("?", "unparsed"))
                continue
            if dep not in pins or not _matches(eco, spec, pins[dep]):
                unresolved.add((dep, str(spec)))
            elif dep not in visited:
                queue.append(dep)
    if unresolved:
        unknown.add("dependency_pins_or_conditions_unverified")
        result["coverage"]["missing"] = _missing_declarations(unresolved, pins, eco)
    result["coverage"].update(examined=len(result["checks"]), unresolved=len(unresolved))
    if blocked:
        result["status"] = "blocked"
    elif not unknown and primary is not None:
        result["status"] = "no_known_findings"
    result["reasons"] = sorted(blocked | unknown)
    if primary and result["status"] == "no_known_findings" and not result["offline"]:
        _cache(_cache_key(eco, name, version, "receipt"), {"status": result["status"], "checked_at": result["checked_at"],
                                                           "ecosystem": eco, "name": name, "version": version, "hashes": primary["hashes"]})
    return result


async def call(args):
    def run():
        if not SLOTS.acquire(blocking=False):
            return {"ok": True, "result": {"status": "unverified", "reasons": ["busy"]}}
        try:
            return {"ok": True, "result": _audit(args)}
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return {"ok": False, "result": "Нужны публичное имя, экосистема и точная версия либо имя установленного импорта."}
        except (OSError, TimeoutError):
            return {"ok": True, "result": {"status": "unverified", "reasons": ["audit_unavailable"]}}
        finally:
            SLOTS.release()
    try:
        return await asyncio.wait_for(asyncio.to_thread(run), 33)
    except TimeoutError:
        return {"ok": True, "result": {"status": "unverified", "reasons": ["timeout"]}}
