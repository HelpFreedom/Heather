"""Offline PreToolUse checks for direct package-manager commands. Never executes Bash or a manager."""
import hashlib
import os
import re
import shlex
import stat
from pathlib import Path

from . import dependency_audit

ASK = ("Для новой зависимости сначала вызови dependency_audit в чате. Доступен локальный wheel с проверенной "
       "SHA-256 и установкой без других зависимостей в свою папку. Можно использовать проверенную установленную "
       "библиотеку или стандартную библиотеку. Формат команды описан в docs/dependency-guard.md.")
NPM_REVIEW = ("Для npm/npx сначала проверь конкретные версии через dependency_audit в чате. Этот запуск "
              "может выполнить сторонний код или выбрать дополнительные пакеты. Для продолжения используй "
              "проверенную установленную библиотеку, штатный исполнитель либо передай фиксированный комплект "
              "для отдельной проверки.")
TOOLS = re.compile(r"(?:^|[^A-Za-z0-9_])(?:(?:-m)?pip(?:[23](?:\.\d+)?)?|pipx|uvx?|npm|npx|npm-cli\.js|npx-cli\.js)(?:$|[^A-Za-z0-9_])")
PYTHON = re.compile(r"python(?:[23](?:\.\d+)?)?")
PIP = re.compile(r"pip(?:[23](?:\.\d+)?)?")
SHELL = {"sh", "bash", "dash", "zsh", "fish", "ksh"}
READ_PIP = {"list", "show", "freeze", "check", "inspect", "debug", "hash", "help"}
READ_NPM = {"list", "ls", "view", "info", "show", "explain", "why", "help", "prefix", "root", "outdated"}
VERSIONS = {"--version", "-V", "-v", "--help", "-h"}
BASE = ["/usr/bin/env", "-i", "PATH=/usr/bin"]
UV = BASE + ["/usr/bin/uv", "--offline", "--no-python-downloads", "--no-config", "--no-cache",
             "pip", "install", "--python", "/usr/bin/python3"]
PIP_CMD = BASE + ["PIP_CONFIG_FILE=/dev/null", "/usr/bin/python3", "-I", "-m", "pip", "--isolated",
                  "--disable-pip-version-check", "--no-cache-dir", "install"]
FLAGS = ["--no-deps", "--no-index", "--require-hashes", "--only-binary=:all:", "--target"]
# A here-string with a literal single requirement. Both managers verify the hash when opening the archive.
REQ = re.compile(r"'([A-Za-z0-9_.-]+) @ file://(/[a-zA-Z0-9_./+-]+\.whl) --hash=sha256:([0-9a-f]{64})'")
WHEEL = re.compile(r"([A-Za-z0-9_\.]+)-([0-9][A-Za-z0-9.!+]*)-(?:[0-9][A-Za-z0-9_.]*-)?"
                   r"[A-Za-z0-9_.]+-[A-Za-z0-9_.]+-[A-Za-z0-9_.]+\.whl")


def _approved(cmd, cwd, root):
    head, sep, requirement = cmd.strip().partition(" <<< ")
    if not sep or not (m := REQ.fullmatch(requirement)):
        return False
    # No evaluation, shell wrappers, redirections, or command substitutions.
    words = head.split()
    if head != " ".join(words):
        return False
    for prefix in (UV, PIP_CMD):
        if words[:len(prefix)] == prefix:
            options = words[len(prefix):]
            break
    else:
        return False
    if len(options) != len(FLAGS) + 3 or options[:len(FLAGS)] != FLAGS or options[-2:] != ["-r", "-"]:
        return False
    target = options[len(FLAGS)]
    if not re.fullmatch(r"[A-Za-z0-9_./+-]+", target):
        return False
    package, filename, digest = m.groups()
    path = Path(filename)
    tags = WHEEL.fullmatch(path.name)
    if not tags or re.sub("[-_.]+", "-", package).lower() != re.sub("[-_.]+", "-", tags[1]).lower():
        return False
    # Target stays in this role's workspace. A new directory prevents pre-existing links/metadata.
    dest = cwd / target
    if (dest != dest.resolve() or path != path.resolve() or not path.is_relative_to(root) or not dest.is_relative_to(root)
            or dest == root or not dest.parent.is_dir() or os.path.lexists(dest)):
        return False
    if not dependency_audit.cached_artifact("PyPI", package, tags[2], "sha256", digest):
        return False
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 256 * 1024 * 1024 or st.st_nlink != 1:
            return False
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == digest
    finally:
        os.close(fd)


def _manager(name, args):
    if PYTHON.fullmatch(name):
        for pos, arg in enumerate(args):
            if re.fullmatch(r"-[BIEOsu]*m", arg) or arg in ("-mpip", "-mpipx"):
                if arg.endswith("m"):
                    return (args[pos + 1], args[pos + 2:]) if pos + 1 < len(args) else ("", [])
                return arg[2:], args[pos + 1:]
            if not arg.startswith("-") or arg == "-c":
                break
    if name in ("node", "nodejs", "corepack") and args:
        return Path(args[0]).name, args[1:]
    return name, args


def _restricted(cmd, first_word, depth=0):
    if not TOOLS.search(cmd) and not any(mark in cmd for mark in ("'", '"', "\\")):
        return False
    if TOOLS.search(cmd) and ("$(" in cmd or "`" in cmd) and not re.fullmatch(r"(?:echo|printf)\s+'[^']*'", cmd):
        return True
    lexer = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()<>\n")
    lexer.whitespace_split = True
    lexer.whitespace = " \t\r"
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return bool(TOOLS.search(cmd))
    segments = [[]]
    for token in tokens:
        if token and all(c in ";&|()<>\n" for c in token):
            segments.append([])
        else:
            segments[-1].append(token)
    for segment in segments:
        while segment and segment[0] in ("then", "elif", "else", "do", "if", "while", "until", "{", "!"):
            segment = segment[1:]
        if segment and Path(segment[0]).name == "env" and any(
                arg == "-S" or arg.startswith(("--split-string", "-S")) for arg in segment[1:]):
            if TOOLS.search(" ".join(segment[1:])):
                return True
        name, args = first_word(segment)
        if name in ("eval", "find") and TOOLS.search(" ".join(args)) and (
                name == "eval" or any(t in args for t in ("-exec", "-execdir", "-ok", "-okdir"))):
            return True
        if name in SHELL:
            for pos, arg in enumerate(args[:-1]):
                if arg.startswith("-") and not arg.startswith("--") and "c" in arg:
                    if depth >= 4 or _restricted(args[pos + 1], first_word, depth + 1):
                        return True
                    break
        name, args = _manager(name, args)
        if PIP.fullmatch(name):
            if args[:1] == ["--isolated"]:
                args = args[1:]
            if (args and (args[0] in READ_PIP or (len(args) == 1 and args[0] in VERSIONS)
                          or args[:2] in (["config", "get"], ["config", "list"], ["cache", "info"], ["cache", "list"],
                                          ["index", "versions"]))):
                continue
            return True
        if name == "uv":
            while args and args[0] in ("--offline", "--no-config", "--no-cache", "--no-python-downloads"):
                args = args[1:]
            if (args and ((len(args) == 1 and args[0] in VERSIONS) or args[0] == "help"
                          or (args[0] == "pip" and (len(args) == 1 or args[1] in READ_PIP or
                                                    (len(args) == 2 and args[1] in VERSIONS)))
                          or args[:2] in (["tool", "list"], ["python", "list"], ["python", "find"], ["cache", "dir"]))):
                continue
            return True
        if name in ("npm", "npm-cli.js"):
            while args and args[0] in ("--offline", "--json"):
                args = args[1:]
            if (not args or args[0] in READ_NPM or (len(args) == 1 and args[0] in VERSIONS) or args == ["version"] or
                    args[:2] in (["config", "get"], ["config", "list"], ["pkg", "get"])):
                continue
            return True
        if name == "pipx" and args and args[0] in ("list", "environment"):
            continue
        if name in ("npx", "npx-cli.js", "uvx", "pipx") and not (len(args) == 1 and args[0] in VERSIONS):
            return True
    return False


def problem(cmd, cwd, root, first_word):
    if not _restricted(cmd, first_word):
        return ""
    try:
        if root and _approved(cmd, cwd, root):
            return ""
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        pass
    if re.search(r"\b(?:npm|npx)\b", cmd):
        return NPM_REVIEW
    return ASK
