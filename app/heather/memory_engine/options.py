"""Owner-controlled options for the optional pipeline."""

import json
from dataclasses import dataclass, field
from pathlib import Path

from .. import config
from .models import ResourceLimits
from .search import Policy


def number(values, key, default, lower, upper, kind=int):
    value = values.get(key, default)
    if type(value) not in (int, float) or not lower <= value <= upper:
        return default
    return kind(value)


def location(values, key, default):
    value = values.get(key)
    if not isinstance(value, str) or not value or "\0" in value:
        return default
    path = Path(value).expanduser()
    return path if path.is_absolute() else config.ROOT / path


@dataclass
class Options:
    policy: Policy = field(default_factory=Policy)
    resources: ResourceLimits = field(default_factory=ResourceLimits)
    llama: Path = Path("/usr/bin/llama-server")
    embedding: Path = config.STATE / "memory-model" / "Qwen3-Embedding-4B-Q4_K_M.gguf"
    ranker: Path = config.STATE / "memory-model" / "Qwen3-Reranker-0.6B"
    python: Path = Path.home() / ".local" / "share" / "heather" / "speech" / ".venv" / "bin" / "python"
    dimensions: int = 1024
    fast_seconds: float = 1.5
    exact_seconds: float = 7.0
    deep_seconds: float = 9.0
    background_seconds: float = 35.0
    refresh_seconds: int = 90
    consolidation_seconds: int = 7200
    heavy_explicit_only: bool = True
    recall_selection_v2: bool = False
    recall_exact_facts: bool = False
    recall_auto_deep: bool = False
    recall_auto_seconds: float = 2.5
    rerank_precise_only: bool = False
    consolidation_external_review: bool = False
    graph_focus_only: bool = False
    warnings: tuple[str, ...] = ()

    @classmethod
    def load(cls, path=None):
        path = path or config.ROOT / "config" / "memory-engine.json"
        defaults = cls()
        try:
            data = json.loads(path.read_text("utf-8"))
            if not isinstance(data, dict):
                raise ValueError
        except FileNotFoundError:
            return defaults
        except (OSError, ValueError):
            defaults.warnings = ("memory_engine_config_invalid",)
            return defaults

        p = defaults.policy
        r = defaults.resources
        limits = ResourceLimits(
            backend="cuda" if data.get("backend") == "cuda" else "cpu",
            cpu_threads=number(data, "cpu_threads", r.cpu_threads, 1, 4),
            min_ram_mib=number(data, "min_ram_mib", r.min_ram_mib, 2400, 20000),
            min_cpu_start_ram_mib=number(data, "min_cpu_start_ram_mib", r.min_cpu_start_ram_mib, 2400, 20000),
            min_vram_mib=number(data, "min_vram_mib", r.min_vram_mib, 3500, 24000),
            idle_seconds=number(data, "idle_seconds", r.idle_seconds, 10, 1200),
            max_load=number(data, "max_load", r.max_load, .25, .9, float),
            context=number(data, "model_context", r.context, 512, 4096),
            batch=number(data, "batch", r.batch, 1, 8),
        )
        candidates = number(data, "candidates", p.candidates, 10, 60)
        policy = Policy(
            candidates=candidates,
            rerank_count=min(candidates, number(data, "rerank_count", p.rerank_count, 10, 30)),
            graph_count=number(data, "graph_count", p.graph_count, 0, 8),
            rrf_k=number(data, "rrf_k", p.rrf_k, 3, 100),
            semantic_lift=number(data, "semantic_lift", p.semantic_lift, 1.5, 8, float),
            rerank_min=number(data, "rerank_min", p.rerank_min, .5, .95, float),
            context_budget=number(data, "chat_bound", p.context_budget, 450, 2400),
            deep_budget=number(data, "recall_bound", p.deep_budget, 700, 5500),
            duplicate_limit=number(data, "duplicate_limit", p.duplicate_limit, .65, .98, float),
            grounding=data.get("grounding") is not False,
            chat_coverage=number(data, "chat_coverage", p.chat_coverage, .25, .9, float),
            recall_coverage=number(data, "recall_coverage", p.recall_coverage, .25, .9, float),
        )
        dimensions = data.get("dimensions", defaults.dimensions)
        if type(dimensions) is not int or dimensions not in (512, 1024, 2560):
            dimensions = defaults.dimensions
        return cls(policy=policy, resources=limits,
                   llama=location(data, "llama_server", defaults.llama),
                   embedding=location(data, "embedding_file", defaults.embedding),
                   ranker=location(data, "ranker_folder", defaults.ranker),
                   python=location(data, "ranker_python", defaults.python), dimensions=dimensions,
                   fast_seconds=number(data, "fast_seconds", defaults.fast_seconds, .25, 3, float),
                   exact_seconds=number(data, "exact_seconds", defaults.exact_seconds, 1, 20, float),
                   deep_seconds=number(data, "deep_seconds", defaults.deep_seconds, 1, 30, float),
                   background_seconds=number(data, "background_seconds", defaults.background_seconds, 5, 90, float),
                   refresh_seconds=number(data, "refresh_seconds", defaults.refresh_seconds, 30, 900),
                   consolidation_seconds=number(data, "consolidation_seconds",
                                                defaults.consolidation_seconds, 1800, 86400),
                   heavy_explicit_only=data.get("heavy_explicit_only") is not False,
                   recall_selection_v2=data.get("recall_selection_v2") is True,
                   recall_exact_facts=data.get("recall_exact_facts") is True,
                   recall_auto_deep=data.get("recall_auto_deep") is True,
                   recall_auto_seconds=number(data, "recall_auto_seconds", defaults.recall_auto_seconds, .5, 5, float),
                   rerank_precise_only=data.get("rerank_precise_only") is True,
                   consolidation_external_review=data.get("consolidation_external_review") is True,
                   graph_focus_only=data.get("graph_focus_only") is True)
