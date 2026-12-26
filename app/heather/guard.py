#!/usr/bin/python3 -I
"""Локальная проверка вызовов PreToolUse. Эвристики команд не обеспечивают изоляцию ОС."""

import json
import os
import re
import shlex
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOME = ROOT / "heather"
USER_HOME = Path.home()
ROLE = os.environ.get("HEATHER_ROLE", "chat")
DEV = os.environ.get("HEATHER_DEV") == "1"

CORE = [HOME / "persona.md", HOME / "CLAUDE.md", HOME / "rules", HOME / ".claude",
        HOME / "self", HOME / "state", HOME / "state-dev", HOME / ".git", HOME / "modules",
        ROOT / "app", ROOT / "ui", ROOT / "config", ROOT / "bin", ROOT / "systemd",
        ROOT / "scripts", ROOT / "browser", ROOT / "assets", ROOT / "modules",
        ROOT / "templates", ROOT / "android", ROOT / "tunnel"]
MEMORY = [HOME / "memory", HOME / "diary"]
INSTR_NAMES = {"CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".mcp.json"}
TMP_OK = [Path("/tmp"), Path("/dev/null"), Path("/dev/stdout"), Path("/dev/stderr")]
RUNTIME_BASE = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
AUDIT_RECEIPTS = [RUNTIME_BASE / mode / "dependency-audits" for mode in ("heather", "heather-dev")]

SECRET_DIRS = [USER_HOME / p for p in (
    ".ssh", ".gnupg", ".password-store", ".local/share/keyrings", ".config/keepassxc", ".config/mozilla",
    ".local/share/heather-material-recovery", ".local/share/heather-material-recovery-dev",
    ".local/share/heather-private-material", ".local/share/heather-private-material-dev",
    ".config/BraveSoftware", ".config/chromium", ".config/google-chrome", ".config/vivaldi",
    ".config/opera", ".config/microsoft-edge", ".mozilla", ".local/share/TelegramDesktop",
    ".claude/.credentials.json", ".claude/settings.json", ".claude/settings.local.json",
    ".claude.json", ".config/gh/hosts.yml", ".netrc",
    ".docker/config.json", ".aws", ".kube")] + [ROOT / "config", HOME / "state/work-accounts", HOME / "state-dev/work-accounts",
    HOME / "state/private-material", HOME / "state-dev/private-material", HOME / "state/firefox-profile", HOME / "state-dev/firefox-profile",
    HOME / "state/firefox-system-home", HOME / "state-dev/firefox-system-home"] + AUDIT_RECEIPTS
SECRET_FILE = re.compile(r"(^|/)(\.env(\.[\w-]+)?|[\w.-]*\.env|secrets?\.(env|json|ya?ml|toml|txt|ini)|[\w.-]*\.kdbx|"
                         r"id_(rsa|ed25519|ecdsa|dsa)(\.pub)?|[\w.-]*\.pem|[\w.-]*\.key|ai_key\.py)$")
SECRET_WORDS = re.compile(r"(\.ssh/|\.gnupg|\.password-store|keyrings|work-accounts|dependency-audits|private-material|heather-material-recovery|firefox-profile|firefox-system-home|\.config/mozilla|\.kdbx|keepassxc|"
                          r"\.credentials\.json|TelegramDesktop/tdata|secrets\.env|/\.env\b|"
                          r"BraveSoftware|google-chrome/|\.mozilla/|chromium/|"
                          r"\.claude/(?:[\w.\-]+/|\.\.?/)*settings|ai_key)")

# Упоминание ядра или памяти в команде: тогда разрешены только читающие программы.
# Ловит и обходные пути (bash -c, python -c, $(…), timeout/xargs rm, perl -pi, x>file).
PROTECTED_WORDS = re.compile(
    r"(?:^|[\s/\"'=:(`])(?:memory|diary|rules|persona\.md|CLAUDE\.md|\.claude|\.git)(?:$|[\s/\"';)`|&>])"
    r"|(?:^|[\s\"'=:(`]|heather/|\./)(?:self|state|state-dev|modules)/"
    r"|" + re.escape(ROOT.name) + r"/(?:app|ui|config|bin|systemd|scripts|assets|templates|modules|android|browser|tunnel|heather/?(?:$|[\s\"';)`]))"
    r"|" + re.escape(ROOT.name) + r"/?(?:$|[\s\"';)`])")
READ_ONLY = {"cat", "ls", "head", "tail", "less", "more", "grep", "rg", "egrep", "fgrep", "wc",
             "file", "stat", "du", "tree", "jq", "sort", "uniq", "cut", "diff", "cmp", "md5sum",
             "sha256sum", "sha1sum", "realpath", "readlink", "basename", "dirname", "pwd", "echo",
             "printf", "test", "[", "true", "date", "column", "nl", "tac", "fold", "fmt", "bat",
             "exiftool", "identify", "ffprobe", "pdftotext", "pdfinfo", "cd", "pushd", "popd"}
GIT_READ = {"log", "diff", "status", "show", "blame", "ls-files", "rev-parse", "shortlog",
            "describe", "grep", "cat-file", "reflog"}
WRAPPERS = {"sudo", "nice", "ionice", "env", "command", "time", "doas", "timeout", "nohup",
            "setsid", "stdbuf", "xargs", "exec", "builtin", "unbuffer", "chronic", "flock"}


def first_word(toks: list[str]) -> tuple[str, list[str]]:
    """Имя программы и её аргументы, пропуская VAR=…, sudo, timeout 5, nice -n 19 и т. п."""
    j = 0
    while j < len(toks):
        t = toks[j]
        if re.match(r"^\w+=", t):
            j += 1
            continue
        name = os.path.basename(t)
        if name in WRAPPERS:
            j += 1
            while j < len(toks) and (toks[j].startswith("-") or re.match(r"^[\d.]+[smhd]?$", toks[j])):
                if toks[j] in ("-n", "-c", "-s", "-k", "-u", "-g", "-I", "-o", "-e") and j + 1 < len(toks):
                    j += 1           # у флага есть значение
                j += 1
            continue
        return name, toks[j + 1:]
    return "", []


def check_protected_mention(cmd: str) -> None:
    """Проверяется каждая простая команда отдельно: `free -h; grep memory /proc/meminfo`
    можно (grep только читает), `timeout 5 rm -rf diary` — нет."""
    if not PROTECTED_WORDS.search(cmd):
        return
    for part in re.split(r"\|\||&&|;|\||\n|&(?!>)", cmd):
        part = part.strip()
        if not part or not PROTECTED_WORDS.search(part):
            continue
        if "$(" in part or "`" in part or "<(" in part or ">(" in part:
            deny("Команда с подстановкой ($(…), `…`) касается ядра или памяти — так нельзя. "
                 "Память меняй инструментами правки, ядро — никак.")
        try:
            toks = shlex.split(part, comments=True)
        except ValueError:
            toks = part.split()
        name, args = first_word(toks)
        if not name:
            continue
        ok = name in READ_ONLY
        if name == "git":
            sub = [a for a in args if not a.startswith("-")]
            ok = bool(sub) and sub[0] in GIT_READ and not ({"-o", "--output"} & set(args))
        if name == "find":
            ok = not ({"-delete", "-exec", "-execdir", "-ok", "-fprint", "-fls"} & set(args))
        if name == "sed":
            ok = not any(a.startswith("-i") or a.startswith("--in-place") or
                         (a.startswith("-") and not a.startswith("--") and "i" in a[1:]) for a in args)
        if not ok:
            deny(f"Команда «{name}» рядом с ядром или памятью ({part[:80]}). Здесь можно только "
                 f"читать (cat, ls, grep, git log…). Память меняй инструментами правки (Edit/Write).")


WRITE_CMDS = {"rm", "rmdir", "unlink", "shred", "mv", "cp", "tee", "truncate", "touch", "mkdir",
              "ln", "chmod", "chown", "chattr", "install", "rsync", "dd", "sed", "perl", "git",
              "find", "trash", "trash-put", "gio"}


def deny(reason: str) -> None:
    sys.stderr.write(reason + "\n")
    sys.exit(2)


def resolve(p: str, cwd: Path) -> Path:
    p = os.path.expandvars(os.path.expanduser(p.strip().strip("'\"")))
    # шаблоны (* ? [) — проверяем по неизменной части пути
    p = re.split(r"[*?\[]", p, maxsplit=1)[0] or "."
    path = Path(p)
    if not path.is_absolute():
        path = cwd / path
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError):
        return Path(os.path.normpath(str(path)))


def under(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def is_secret(path: Path) -> bool:
    return any(under(path, s) for s in SECRET_DIRS) or bool(SECRET_FILE.search(str(path)))


KEY_HELPER = Path(__file__).resolve().parent / "ai_key.py"   # помощник ключа входа — как секрет


def check_glob(tok: str, cwd: Path) -> None:
    """Аргумент с шаблоном (* ? [) может читать секреты, хотя слова «секреты» в команде нет:
    `cat ../config/*`, `cat ~/.claude/set*`, `grep -r … ../*/*`, `exec …/ai_k*.py`. Папка
    шаблона — та, где стоит первый знак шаблона (путь может стоять внутри кода: glob('../config/*')).
    Внутри секретной папки нельзя любой шаблон. Шаблон идёт и дальше по папкам (`../*/*`) —
    нельзя, если под папкой есть секреты. Шаблон в последней части — нельзя, если он может
    совпасть с секретом прямо в этой папке (`~/.claude/set*` — settings.json)."""
    m = re.search(r"[*?\[]", tok)
    if not m:
        return
    head = tok[:m.start()]
    cut = head.rfind("/") + 1
    path = head[max(head.rfind(c) for c in " \t'\"(`=") + 1:cut]
    folder = resolve(path if "/" in path else ".", cwd)
    entries = SECRET_DIRS + [KEY_HELPER]
    if is_secret(folder):
        deny(f"Шаблон «{tok[:60]}» внутри папки с секретами (ключи, пароли, токены) — так нельзя.")
    first = tok[cut:]
    if "/" in first or "**" in tok:
        if any(under(s, folder) for s in entries):
            deny(f"Шаблон «{tok[:60]}» заходит во все папки, а среди них есть секреты "
                 f"(ключи, пароли, токены) — уточни путь.")
        return
    first = re.split(r"[\"')]", first, maxsplit=1)[0]   # хвост кода после шаблона: glob('…/ai_k*.py')[0]
    w = re.search(r"[*?\[]", first)
    if not w:
        return
    pre = first[:w.start()]
    suf = first[max(first.rfind(c) for c in "*?[") + 1:]
    for s in entries:
        if s.parent == folder and s.name.startswith(pre) and len(s.name) >= len(pre) + len(suf) \
                and s.name.endswith(suf):
            deny(f"Шаблон «{tok[:60]}» зацепит секреты ({s.name}) — их не читаем.")


def check_write(path: Path, via_tool: bool, destructive: bool = False) -> None:
    """Можно ли этой роли писать/удалять path. via_tool — Edit/Write, а не команда.
    destructive — команда удаляет/переносит: тогда нельзя и «папку, внутри которой ядро/память»."""
    if any(under(path, receipt) or (destructive and under(receipt, path)) for receipt in AUDIT_RECEIPTS):
        deny("Квитанции проверок зависимостей записывает только их исполнитель.")
    if not under(path, ROOT) and any(under(path, t) for t in TMP_OK):
        return
    if destructive and any(under(p, path) for p in CORE + MEMORY):
        deny(f"«{path}» содержит ядро или память — удалять и переносить её целиком нельзя.")
    if not under(path, HOME):
        deny(f"Писать можно только в своей папке ({HOME}) и в /tmp. «{path}» — вне её. "
             f"Если это нужно — обратись к хозяину.")
    if path.name in INSTR_NAMES:
        deny(f"«{path.name}» — файл инструкций; создавать и менять их нельзя.")
    for c in CORE:
        if under(path, c):
            deny(f"«{path.relative_to(ROOT)}» — ядро (характер, правила, настройки, код). "
                 f"Его меняет только хозяин.")
    if any(under(path, m) for m in MEMORY):
        if DEV:
            deny("Тестовый режим: память и дневник сейчас только для чтения.")
        if ROLE not in ("chat", "sleep"):
            deny("Этой роли запись в память и дневник недоступна.")
        if not via_tool:
            deny("Память и дневник меняй только инструментами правки (Edit/Write), а не "
                 "командами — так каждое изменение видно хозяину. Удалять записи нельзя: "
                 "ошиблась — допиши поправку.")
        return


POWER_SUSPEND = re.compile(r"\b(systemctl|loginctl)\s+(-\S+\s+)*(suspend|hibernate|hybrid-sleep|"
                           r"suspend-then-hibernate)\b")
POWER_OFF = re.compile(r"\b(systemctl|loginctl)\s+(-\S+\s+)*(poweroff|reboot|halt|kexec|"
                       r"soft-reboot|kill-session|terminate-session|terminate-user)\b"
                       r"|(^|[;&|\s(`])(shutdown|poweroff|reboot|halt)\b")


def check_bash(cmd: str, cwd: Path) -> None:
    if re.search(r"(?<![\w-])heather-module(?![\w-])", cmd):
        deny("Подключать и обновлять постоянные модули можно только извне.")
    if POWER_SUSPEND.search(cmd):
        deny("Компьютер усыпляй инструментом suspend_after_reply: сначала договори (попрощайся), "
             "а программа сама уложит его в сон после твоей реплики. Иначе ты уснёшь посреди "
             "собственного ответа.")
    if POWER_OFF.search(cmd):
        deny("Выключать, перезагружать и завершать сеанс нельзя (rules/safety.md, «Сон системы»).")
    if SECRET_WORDS.search(cmd):
        deny("Команда касается секретов (ключи, пароли, токены, профили браузеров) — их не трогаем.")
    # The project hook runs under python -I. Only import helper modules from the daemon's source.
    app_dir = str(Path(__file__).resolve().parents[1])
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)
    from heather import dependency_guard
    root = HOME / "tmp" if ROLE == "chat" else None
    if reason := dependency_guard.problem(cmd, cwd, root, first_word):
        deny(reason)
    check_protected_mention(cmd)
    # разбиваем на простые команды
    for part in re.split(r"\|\||&&|;|\||\n|&(?!>)", cmd):
        part = part.strip()
        cd = re.match(r"^(?:cd|pushd)\s+(\S+)\s*$", part)
        if cd:
            cwd = resolve(cd.group(1), cwd)
            if any(under(cwd, receipt) for receipt in AUDIT_RECEIPTS):
                deny("Квитанции проверок доступны только штатному исполнителю.")
            continue
        if not part:
            continue
        try:
            toks = shlex.split(part, comments=True)
        except ValueError:
            toks = part.split()
        if not toks:
            continue
        # shlex removes quoting. In a literal-only print command "[skip] a/b" never
        # expands or opens a file, even when this working directory contains a secret.
        # Commands with redirection, substitution or unquoted patterns still take the full guard.
        literal_print = re.fullmatch(
            r"""(?:echo|printf)(?:[ \t]+(?:'[^'\n]*'|"[^"\\$`\n]*"))+""", part)
        paths = []
        for t in (() if literal_print else toks):
            try:
                if not t.startswith("-"):
                    resolved = resolve(t, cwd)
                    paths.append(resolved)
                    if any(under(resolved, receipt) for receipt in AUDIT_RECEIPTS):
                        deny("Квитанции проверок доступны только штатному исполнителю.")
                check_glob(t, cwd)
            except SystemExit:
                raise                           # deny()
            except Exception:  # noqa: BLE001
                pass
        # перенаправления в файлы
        targets: list[str] = []
        # перенаправления в файлы (и «x>file» без пробелов); >&1 и т. п. — не файлы
        for m in re.finditer(r"(?<![<>])(?:\d|&)?>>?\|?\s*(?!&)([^\s;|&<>()]+)", part):
            targets.append(m.group(1).strip("'\""))
        name, args = first_word(toks)
        if (name in ("firefox", "firefox-bin", "firefox-esr", "sensible-browser", "x-www-browser")
                or name in ("xdg-open", "gio", "gtk-launch", "open", "flatpak", "systemd-run", "setsid",
                            "nohup", "env", "exec", "command", "sh", "bash")
                and (re.search(r"\bfirefox\b", part, re.I) or
                     re.search(r"\b(?:xdg-open|gio|gtk-launch|open)\b.*(?:https?://|\.html?\b)", part, re.I))):
            deny("Для запуска Firefox используй firefox(action=connect). Нужно подтверждение хозяина.")
        if (name in ("rg", "find", "tar", "zip", "rsync") or
                (name in ("grep", "cp") and any(t.startswith("-") and ("r" in t or "R" in t) for t in args))):
            if any(under(receipt, p) for receipt in AUDIT_RECEIPTS for p in paths):
                deny("В выбранном дереве есть закрытые квитанции проверок зависимостей.")
        if not name:
            for t in targets:
                check_write(resolve(t, cwd), via_tool=False)
            continue
        args = [a for a in args if not re.match(r"^(\d*|&)>>?", a)]
        if name in WRITE_CMDS:
            files = [a for a in args if not a.startswith("-")]
            if name == "sed" or name == "perl":
                inplace = any(a.startswith("-i") or a.startswith("--in-place") or
                              (a.startswith("-") and not a.startswith("--") and "i" in a[1:])
                              for a in args)
                if not inplace:
                    files = []
                elif files:
                    files = files[1:]          # первый — выражение (у perl — после -e)
            elif name in ("cp", "install", "rsync", "mv") and ("-t" in args or any(a.startswith("--target-directory") for a in args)):
                k = args.index("-t") if "-t" in args else -1
                files = [args[k + 1]] if k >= 0 and k + 1 < len(args) else [
                    a.split("=", 1)[1] for a in args if a.startswith("--target-directory=")]
                if name == "mv":
                    files += [a for a in args if not a.startswith("-") and a not in files]
            elif name == "cp" or name == "install" or name == "rsync":
                files = files[-1:]
            elif name == "dd":
                files = [a[3:] for a in args if a.startswith("of=")]
            elif name == "git":
                destructive = {"reset", "checkout", "clean", "rm", "restore", "stash", "mv",
                               "filter-branch", "filter-repo", "rebase", "commit", "push", "init"}
                gdir = None
                sub = []
                k = 0
                while k < len(args):
                    a = args[k]
                    if a in ("-C", "-c", "--git-dir", "--work-tree"):
                        if a == "-C" and k + 1 < len(args):
                            gdir = args[k + 1]
                        k += 2
                        continue
                    if not a.startswith("-"):
                        sub.append(a)
                    k += 1
                files = [gdir or "."] if (sub and sub[0] in destructive) else []
            elif name == "find":
                files = [a for a in args if not a.startswith("-")][:1] if (
                    "-delete" in args or ("-exec" in args and any(x in args for x in ("rm", "mv", "shred")))) else []
            elif name == "gio":
                files = args[1:] if args and args[0] in ("trash", "remove", "move", "copy") else []
            elif name in ("chmod", "chown"):
                files = files[1:]
            elif name == "mkdir" or name == "touch":
                pass
            targets += files
        destructive = name in {"rm", "rmdir", "unlink", "shred", "mv", "git", "find", "rsync",
                               "gio", "trash", "trash-put"}
        for t in targets:
            if t in ("-", ""):
                continue
            check_write(resolve(t, cwd), via_tool=False, destructive=destructive)


def consider(tool, inp):
    address = os.environ.get("HEATHER_SOCKET")
    if not address or ROLE != "chat" or not isinstance(inp, dict):
        return
    import socket
    request = {"op": "consider", "tool": tool}
    if tool.endswith(("__generate_image", "__generate_images")):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import frame_spec
        request["frames"] = frame_spec.frames(inp)
        reason = inp.get("experiment")
        request["experiment"] = isinstance(reason, str) and 12 <= len(reason.strip()) <= 300
        request["portrait"] = inp.get("portrait") is True
    if tool.endswith("__set_timer"):
        request["minutes"] = str(inp.get("in_minutes", ""))[:32]
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(1.0)
            connection.connect(address)
            connection.sendall((json.dumps(request) + "\n").encode())
            with connection.makefile("rb") as reply:
                result = json.loads(reply.readline(8192))
        if isinstance(result, dict) and result.get("hold"):
            deny(str(result["hold"])[:500])
        if isinstance(result, dict) and result.get("hint"):
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                              "additionalContext": str(result["hint"])[:1000]}}, ensure_ascii=False))
    except (ValueError, OSError):
        pass  # дополнительная сверка не заменяет проверки модулей и разрешений


def main() -> None:
    try:
        ev = json.load(sys.stdin)
    except ValueError:
        return
    tool = ev.get("tool_name", "")
    inp = ev.get("tool_input") or {}
    cwd = Path(ev.get("cwd") or HOME)

    # Для инициативы и дописки демон разрешает только подготовку сообщения.
    if tool.startswith(("mcp__mod_", "mcp__heather__")) or tool in (
            "Bash", "Edit", "Write", "MultiEdit", "NotebookEdit", "Read", "Glob", "Grep"):
        consider(tool, inp)
    if tool == "mcp__mod_image_gen__generate_images":
        # -I исключает рабочую папку из sys.path. Берём код только из папки самого сторожа.
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import behavior_rules

        state = HOME / ("state-dev" if DEV else "state")
        if isinstance(inp, dict) and (why := behavior_rules.image_batch_problem(state / behavior_rules.FILE_NAME, inp)):
            deny(why)
    elif tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        p = inp.get("file_path") or inp.get("notebook_path") or ""
        if p:
            path = resolve(p, cwd)
            if is_secret(path):
                deny("Это файл с секретами — его не трогаем.")
            check_write(path, via_tool=True)
    elif tool in ("Read", "Glob", "Grep"):
        p = inp.get("file_path") or inp.get("path") or ""
        pat = inp.get("pattern") or ""
        if p and is_secret(resolve(p, cwd)):
            deny("Это секреты (ключи, пароли, токены, профили браузеров) — их не читаем.")
        if tool in ("Glob", "Grep") and p:
            rp = resolve(p, cwd)
            if any(under(sd, rp) for sd in SECRET_DIRS if sd.is_dir()):
                deny(f"Поиск по «{rp}» целиком зацепит секреты (ключи, пароли, браузеры). "
                     f"Ищи в конкретной папке.")
        if tool == "Glob" and SECRET_WORDS.search(pat):
            deny("Это секреты — их не ищем.")
    elif tool == "Bash":
        check_bash(inp.get("command") or "", cwd)


if __name__ == "__main__":
    main()
