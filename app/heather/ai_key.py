#!/usr/bin/python3 -I
"""Optional Claude Code API key helper. Reads a local secret, never included in the source tree."""

import os
import sys
from pathlib import Path

# Не resolve(): по ссылке на этот файл ключ искать нельзя — только настоящий путь
_HERE = Path(__file__).absolute()
ROOT = _HERE.parents[2] if len(_HERE.parents) > 2 else _HERE
SECRETS = ROOT / "config" / "secrets.env"
KEY = "ZAI_AUTH_TOKEN"


def token(secrets: Path | None = None) -> str:
    """Ключ из KEY=VALUE-файла (тот же формат читает config.load_secrets). Нет — пусто."""
    try:
        lines = (secrets or SECRETS).read_text("utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == KEY:
            return v.strip().strip('"').strip("'")
    return ""


def called_by_claude(proc: str = "/proc") -> bool:
    """Родитель — исполняемый файл claude (а не оболочка её инструмента Bash)."""
    try:
        argv = Path(proc, str(os.getppid()), "cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    return bool(argv) and bool(argv[0]) and os.path.basename(os.fsdecode(argv[0])) == "claude"


def main(argv: list[str], out=None, err=None) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    if argv == ["--check"]:
        have = bool(token())
        out.write(f"Ключ {KEY} в config/secrets.env: {'есть' if have else 'НЕТ'}\n")
        return 0 if have else 1
    if argv:
        err.write("ai_key.py: единственный аргумент — --check\n")
        return 2
    if not called_by_claude():
        err.write("ai_key.py: ключ отдаётся только самому Claude Code\n")
        return 1
    key = token()
    if not key:
        err.write(f"ai_key.py: в config/secrets.env нет {KEY}\n")
        return 1
    out.write(key)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
