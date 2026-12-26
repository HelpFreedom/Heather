"""Короткие замеры уровня отдельных потоков вывода PulseAudio / PipeWire."""

from array import array
import json
import os
import selectors
import subprocess
import sys
import time

RATE = 32_000                      # ресемплер отсекает частоты выше 16 кГц
FRAMES = RATE // 10                # 100 мс, два канала по 16 бит
SAMPLE_BYTES = FRAMES * 4
MIN_RMS = 65                       # около −54 dBFS
READ_TIMEOUT = 0.30
MAX_STREAMS = 6


def audible(pcm: bytes) -> bool:
    """Достаточный среднеквадратичный уровень хотя бы в одном канале."""
    if len(pcm) != SAMPLE_BYTES:
        raise ValueError("неполный замер потока")
    samples = array("h", pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    limit = FRAMES * MIN_RMS ** 2
    return any(sum(s * s for s in samples[ch::2]) >= limit for ch in range(2))


def measure(inputs: list[dict], run, env: dict) -> dict[int, bool]:
    """Карта индексов с надёжным замером. Пропуск означает, что уровень неизвестен.

    parec подключается к monitor_source нужного выхода и выбирает один sink input.
    Несколько потоков измеряются параллельно с общим сроком ожидания. PCM живёт только в памяти.
    """
    targets = {s["index"]: s["sink"] for s in inputs
               if type(s.get("index")) is int and type(s.get("sink")) is int}
    if not targets:
        return {}
    rc, out, _ = run(["pactl", "-f", "json", "list", "sinks"], timeout=0.25)
    if rc:
        return {}
    try:
        sinks = json.loads(out)
    except ValueError:
        return {}
    if not isinstance(sinks, list):
        return {}
    monitors = {s.get("index"): s["monitor_source"] for s in sinks if isinstance(s, dict)
                and type(s.get("index")) is int and isinstance(s.get("monitor_source"), str)
                and s["monitor_source"].endswith(".monitor")}
    levels = {}
    children = []
    try:
        with selectors.DefaultSelector() as ready:
            for index, sink in list(targets.items())[:MAX_STREAMS]:
                monitor = monitors.get(sink)
                if not monitor:
                    continue
                try:
                    child = subprocess.Popen(
                        ["parec", "--raw", f"--rate={RATE}", "--channels=2", "--format=s16le",
                         "--latency-msec=30", f"--device={monitor}", f"--monitor-stream={index}"],
                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
                except FileNotFoundError:
                    break
                except OSError:
                    continue
                children.append(child)
                ready.register(child.stdout, selectors.EVENT_READ, (index, bytearray()))
            deadline = time.monotonic() + READ_TIMEOUT
            while ready.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                for key, _ in ready.select(remaining):
                    index, data = key.data
                    try:
                        block = os.read(key.fd, SAMPLE_BYTES - len(data))
                    except OSError:
                        block = b""
                    data.extend(block)
                    if len(data) == SAMPLE_BYTES:
                        levels[index] = audible(data)
                    if not block or len(data) == SAMPLE_BYTES:
                        ready.unregister(key.fileobj)
    finally:
        for child in children:
            child.kill()
        for child in children:
            child.stdout.close()
            child.wait()
    return levels
