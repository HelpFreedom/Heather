"""Private, lazy inference processes. No network endpoints or inherited credentials."""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import math
import os
import socket
import time
from array import array
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from ..listen import free_vram_mib
from .repository import VectorSpec

EMBED_REVISION = "b6feb6387e00ec0492c0b1b97b9e6ec22cf26d74"
EMBED_HASH = "2b0cf8f17b4c723c27303015383c27ec4bf2d8314bb677d05e920dd70bb0f16b"
RERANK_HASH = "27cd75a405b9c1b46b59abfd88aaa209e6fed2a1972cde9b70e7659537c5e65b"
INSTRUCTION = "Given a memory search query, retrieve notes, facts or lessons that answer the query"
MAX_RESPONSE = 2 * 1024 * 1024
MAX_RERANK_RESPONSE = 8192


class ModelUnavailable(RuntimeError):
    pass


@dataclass
class ResourceLimits:
    backend: str = "cpu"
    cpu_threads: int = 2
    min_ram_mib: int = 3400
    min_cpu_start_ram_mib: int = 4800
    min_vram_mib: int = 4300
    idle_seconds: int = 60
    max_load: float = .65
    context: int = 1024
    batch: int = 4


def available_ram_mib() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return 0


def model_env(backend: str) -> dict:
    env = {"PATH": os.defpath, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
           "HF_HUB_DISABLE_TELEMETRY": "1", "TOKENIZERS_PARALLELISM": "false"}
    if backend == "cpu":
        env["CUDA_VISIBLE_DEVICES"] = ""
    return env


class CheckedArtifact:
    def __init__(self, path: Path, sha256: str):
        self.path = path
        self.sha256 = sha256
        self.verified = None

    def installed(self) -> bool:
        return self.path.is_file() and not self.path.is_symlink()

    def check(self) -> None:
        if not self.installed():
            raise ModelUnavailable("weights_missing")
        st = self.path.stat()
        stamp = st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
        if stamp == self.verified:
            return
        with self.path.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != self.sha256:
            raise ModelUnavailable("weights_checksum")
        self.verified = stamp


def normalized(values, dimensions: int, source_dimensions: int | None = None) -> array:
    if (not isinstance(values, list) or len(values) < dimensions
            or (source_dimensions and len(values) != source_dimensions)):
        raise ModelUnavailable("vector_dimension")
    out = values[:dimensions]
    if any(type(value) not in (float, int) or not math.isfinite(value) for value in out):
        raise ModelUnavailable("vector_invalid")
    norm = math.sqrt(sum(value * value for value in out))
    if not math.isfinite(norm) or norm <= 0:
        raise ModelUnavailable("vector_invalid")
    return array("f", (value / norm for value in out))


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path: Path, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(os.fspath(self.path))
        except BaseException:
            sock.close()
            raise
        self.sock = sock


def local_http(socket_path: Path, route: str, payload: dict | None = None, *, timeout=5) -> tuple[int, dict]:
    client = UnixHTTP(socket_path, timeout=timeout)
    try:
        if payload is None:
            client.request("GET", route)
        else:
            client.request("POST", route, json.dumps(payload), {"Content-Type": "application/json"})
        response = client.getresponse()
        wire = response.read(MAX_RESPONSE + 1)
        if len(wire) > MAX_RESPONSE:
            raise ModelUnavailable("response_size")
        try:
            data = json.loads(wire)
        except (ValueError, UnicodeError) as error:
            raise ModelUnavailable("response_format") from error
        if not isinstance(data, dict):
            raise ModelUnavailable("response_format")
        return response.status, data
    finally:
        client.close()


class Child:
    def __init__(self, limits: ResourceLimits):
        self.limits = limits
        self.process = None
        self.retry_at = 0.0

    async def spawn(self, argv: list[str], *, pipes=False, response_limit=MAX_RESPONSE):
        if Path("/usr/bin/nice").is_file():
            argv = ["/usr/bin/nice", "-n", "8", *argv]
        pending = asyncio.create_task(asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE if pipes else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if pipes else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL, env=model_env(self.limits.backend),
            limit=response_limit))
        try:
            self.process = await asyncio.shield(pending)
        except asyncio.CancelledError:
            try:
                self.process = await pending
            except OSError:
                pass
            await self.close()
            raise

    async def close(self):
        process, self.process = self.process, None
        if process is not None:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()


class QwenEncoder(Child):
    def __init__(self, binary: Path, weights: Path, dimensions: int, limits: ResourceLimits):
        super().__init__(limits)
        if dimensions not in (512, 1024, 2560):
            raise ValueError("Qwen dimensions")
        self.binary = binary
        self.artifact = CheckedArtifact(weights, EMBED_HASH)
        self.spec = VectorSpec("Qwen3-Embedding-4B", EMBED_REVISION, "GGUF Q4_K_M",
                               dimensions, f"qwen-instruct-last-l2-v1/context-{limits.context}")
        self.directory = None
        self.socket_path = None

    def installed(self) -> bool:
        return self.binary.is_absolute() and os.access(self.binary, os.X_OK) and self.artifact.installed()

    async def encode(self, texts: list[str], *, query=False):
        if not self.installed():
            raise ModelUnavailable("llama_server_or_weights_missing")
        if not texts:
            return []
        if self.process is None or self.process.returncode is not None:
            await self.close()
            await asyncio.to_thread(self.artifact.check)
            self.directory = TemporaryDirectory(prefix="hz-emb-")
            self.socket_path = Path(self.directory.name) / "model.sock"
            argv = [str(self.binary), "-m", str(self.artifact.path), "--host", str(self.socket_path),
                    "--embedding", "--no-ui", "--no-slots", "--pooling", "last", "--parallel", "1",
                    "--threads", str(self.limits.cpu_threads), "-c", str(self.limits.context),
                    "--n-gpu-layers", "99" if self.limits.backend == "cuda" else "0"]
            await self.spawn(argv)
            while True:
                if self.process.returncode is not None:
                    raise ModelUnavailable("llama_start_failed")
                try:
                    status, _ = await asyncio.to_thread(local_http, self.socket_path, "/health")
                    if status == 200:
                        break
                except OSError:
                    pass
                await asyncio.sleep(.12)
        # Bound text before inference so even byte-level tokenization fits the selected context.
        bound = max(128, self.limits.context - 170)
        pieces = [text.encode()[:bound].decode("utf-8", "ignore") for text in texts]
        if query:
            pieces = [f"Instruct: {INSTRUCTION}\nQuery: {piece}" for piece in pieces]
        status, data = await asyncio.to_thread(local_http, self.socket_path, "/v1/embeddings",
                                              {"input": pieces, "encoding_format": "float"}, timeout=95)
        if status != 200:
            raise ModelUnavailable("llama_embedding_failed")
        rows = data.get("data")
        if not isinstance(rows, list) or len(rows) != len(pieces):
            raise ModelUnavailable("embedding_count")
        indexed = {r.get("index"): r.get("embedding") for r in rows if isinstance(r, dict)}
        return [normalized(indexed.get(i), self.spec.dimension, 2560) for i in range(len(pieces))]

    async def close(self):
        await super().close()
        if self.directory:
            self.directory.cleanup()
            self.directory = None
            self.socket_path = None


class QwenRanker(Child):
    def __init__(self, python: Path, folder: Path, limits: ResourceLimits):
        super().__init__(limits)
        self.python = python
        self.folder = folder
        self.artifact = CheckedArtifact(folder / "model.safetensors", RERANK_HASH)

    def installed(self):
        config_files = ("config.json", "tokenizer.json", "tokenizer_config.json")
        return (self.python.is_absolute() and os.access(self.python, os.X_OK) and self.artifact.installed()
                and all((self.folder / name).is_file() for name in config_files))

    async def score(self, query: str, texts: list[str]):
        if not self.installed():
            raise ModelUnavailable("reranker_weights_or_python_missing")
        if self.process is None or self.process.returncode is not None:
            await self.close()
            await asyncio.to_thread(self.artifact.check)
            await self.spawn([str(self.python), "-I", str(Path(__file__).with_name("rerank_worker.py")),
                              str(self.folder), self.limits.backend, str(self.limits.cpu_threads),
                              str(self.limits.context), str(self.limits.batch)], pipes=True,
                             response_limit=MAX_RERANK_RESPONSE)
        payload = json.dumps({"query": query[:900], "texts": [t[:3200] for t in texts]}, ensure_ascii=False)
        self.process.stdin.write((payload + "\n").encode())
        await self.process.stdin.drain()
        try:
            wire = await self.process.stdout.readline()
        except ValueError as error:
            raise ModelUnavailable("reranker_response_size") from error
        if len(wire) > MAX_RERANK_RESPONSE:
            raise ModelUnavailable("reranker_response_size")
        try:
            result = json.loads(wire)
        except (ValueError, RecursionError) as error:
            raise ModelUnavailable("reranker_response") from error
        if not isinstance(result, dict):
            raise ModelUnavailable("reranker_response")
        if result.get("error") == "oom":
            raise ModelUnavailable("oom")
        scores = result.get("scores")
        if (not isinstance(scores, list) or len(scores) != len(texts)
                or any(type(score) not in (float, int) or not 0 <= score <= 1 for score in scores)):
            raise ModelUnavailable("reranker_response")
        return scores


class ModelPool:
    """A single heavy slot with a cancellable, time-limited operation."""

    def __init__(self, limits: ResourceLimits, busy):
        self.limits = limits
        self.busy = busy
        self.lock = asyncio.Lock()
        self.active = None
        self.operation = None
        self.used_at = 0.0
        self.generation = 0

    async def call(self, model, function, *args, timeout: float, **kwargs):
        if model is None or not model.installed():
            raise ModelUnavailable("model_missing")
        if time.monotonic() < model.retry_at:
            raise ModelUnavailable("model_backoff")
        if self.lock.locked():
            raise ModelUnavailable("heavy_slot_busy")
        async with self.lock:
            generation = self.generation
            if self.busy():
                raise ModelUnavailable("voice_or_background_priority")
            if self.active is not model:
                await self.unload()
                self.active = model
            starting = model.process is None or model.process.returncode is not None
            ram_floor = self.limits.min_ram_mib
            if starting and self.limits.backend == "cpu":
                ram_floor = max(ram_floor, self.limits.min_cpu_start_ram_mib)
            if available_ram_mib() < ram_floor:
                await self.unload()
                raise ModelUnavailable("cpu_start_ram_budget" if ram_floor > self.limits.min_ram_mib else "ram_budget")
            if os.getloadavg()[0] > max(1, os.cpu_count() or 1) * self.limits.max_load:
                raise ModelUnavailable("cpu_budget")
            if self.limits.backend == "cuda" and starting:
                free = await asyncio.to_thread(free_vram_mib)
                if free is None or free < self.limits.min_vram_mib:
                    await self.unload()
                    raise ModelUnavailable("vram_budget")
            if generation != self.generation or self.busy():
                await self.unload()
                raise ModelUnavailable("model_preempted")
            async def run():
                return await function(*args, **kwargs)
            self.operation = asyncio.create_task(run())
            try:
                answer = await asyncio.wait_for(self.operation, timeout)
                self.used_at = time.monotonic()
                return answer
            except asyncio.CancelledError:
                await self.unload()
                if asyncio.current_task().cancelling():
                    raise
                raise ModelUnavailable("model_preempted") from None
            except TimeoutError:
                model.retry_at = time.monotonic() + 20
                await self.unload()
                raise ModelUnavailable("model_timeout") from None
            except (ModelUnavailable, OSError, ValueError, RuntimeError, http.client.HTTPException) as error:
                model.retry_at = time.monotonic() + 60
                await self.unload()
                if isinstance(error, ModelUnavailable):
                    raise
                raise ModelUnavailable("local_backend_error") from None
            finally:
                self.operation = None

    async def unload(self):
        active, self.active = self.active, None
        if active is not None:
            await active.close()

    async def idle(self):
        if not self.lock.locked() and self.active and time.monotonic() - self.used_at >= self.limits.idle_seconds:
            async with self.lock:
                await self.unload()

    async def preempt(self):
        self.generation += 1
        if self.operation is not None:
            self.operation.cancel()
        async with self.lock:
            await self.unload()
