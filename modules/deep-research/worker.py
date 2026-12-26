"""Рабочий процесс deep-research: выполняет одну задачу и выходит.

Запускает его датчик: python3 worker.py <id> [--state DIR] [--config FILE], в своей группе
процессов. SIGTERM (отмена или остановка датчика) — завершает подпроцесс claude и выходит;
итог тогда не пишется (статус уже поставил тот, кто остановил).
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path

from core import ID_RE, Store, load_config
from research import run_job


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("job_id")
    ap.add_argument("--state")
    ap.add_argument("--config")
    a = ap.parse_args(argv)
    if not ID_RE.match(a.job_id):
        return 2
    os.umask(0o077)
    box: list = []

    def _term(*_):
        for r in box:
            r.kill_child()
        os._exit(143)
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    store = Store(Path(a.state) if a.state else None)
    cfg = load_config(Path(a.config) if a.config else None)
    env = dict(os.environ)
    local_bin = str(Path.home() / ".local/bin")             # там claude (как у демона)
    if local_bin not in env.get("PATH", "").split(":"):
        env["PATH"] = f"{env.get('PATH', '/usr/bin:/bin')}:{local_bin}"
    job = run_job(store, a.job_id, cfg, base_env=env, runner_box=box)
    return 0 if job and job.get("status") == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
