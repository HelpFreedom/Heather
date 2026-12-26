"""Локальные замеры поиска для Study на размеченных синтетических данных."""

import json
from dataclasses import asdict, dataclass
from hashlib import sha256

from .memory_engine.dataset import Case, challenge_corpus, corpus
from .memory_engine.experiment import evaluate

MAX_QUERIES = 12
SPLIT = "holdout"
VARIANTS = {
    "A": "Поиск по началам слов",
    "B": "Поиск с учётом названий и версий",
}
METRICS = ("recall_at_5", "queries", "absent_queries", "missed", "wrong_scope", "false_when_absent")


@dataclass(frozen=True)
class Profile:
    question: str
    criterion: str
    category: str
    metrics: tuple[tuple[str, str], ...]
    followup_profile: str = ""
    followup_gap: str = ""


PROFILES = {
    "paraphrase": Profile(
        "Как лексический поиск Хизер справляется с русскими перефразировками?",
        "Ожидаемая запись должна быть в первых пяти результатах. Сравнить число пропусков в двух режимах.",
        "paraphrase",
        (("missed", "Запросы с пропущенной эталонной записью"),),
        "entities",
        "Для запросов с версией или датой нужно отдельно проверить, сохраняется ли нужная запись "
        "без подстановки похожих сведений из другой версии или периода.",
    ),
    "entities": Profile(
        "Как лексический поиск Хизер различает указанные версии и даты?",
        "В первых пяти результатах должна быть эталонная запись. Записи других версий и дат "
        "из разметки не должны попадать в выдачу.",
        "entities",
        (("wrong_scope", "Попадания размеченных записей с неверной версией или датой"),
         ("missed", "Запросы с пропущенной эталонной записью")),
        "abstention",
        "Проверка сопоставляла варианты при наличии верного ответа. Осталось выяснить, "
        "что поисковые режимы возвращают, если ответ отсутствует, а близкие по теме записи есть.",
    ),
    "abstention": Profile(
        "Как часто лексический поиск подставляет записи, когда ответа в памяти нет?",
        "Для каждого размеченного запроса без ответа ожидается пустая выдача. "
        "Сравнить число непустых выдач.",
        "absent",
        (("false_when_absent", "Непустые выдачи при отсутствии ответа"),),
    ),
    "mixed_terms": Profile(
        "Как лексический поиск Хизер находит термины на английском внутри русских запросов?",
        "Для каждого смешанного запроса проверить наличие размеченной записи в первых пяти результатах. "
        "Сравнить число пропусков у двух режимов.",
        "mixed",
        (("missed", "Смешанные запросы с пропущенной эталонной записью"),),
    ),
}


def _sample(rows: list[Case], category: str) -> list[Case]:
    cases = [row for row in rows if row.category == category and row.split == SPLIT]
    if not cases:
        raise ValueError(f"Нет размеченных запросов для профиля {category}")
    if category == "absent":
        # Начало challenge-набора содержит близкие по теме запросы без ответа.
        return cases[:MAX_QUERIES]
    if len(cases) <= MAX_QUERIES:
        return cases
    last = len(cases) - 1
    return [cases[index * last // (MAX_QUERIES - 1)] for index in range(MAX_QUERIES)]


async def measure(profile: str) -> dict:
    """Сравнить два лексических режима на одном ограниченном наборе запросов."""
    if not isinstance(profile, str) or profile not in PROFILES:
        raise ValueError(f"Неизвестный профиль локального замера {profile}")
    spec = PROFILES[profile]
    if profile == "abstention":
        dataset = "challenge_corpus"
        records, rows, _ = challenge_corpus()
    else:
        dataset = "corpus"
        records, rows, _ = corpus()
    cases = _sample(rows, spec.category)
    results = await evaluate(records, cases, [], variants=tuple(VARIANTS))
    comparison = {variant: {metric: results[variant][metric] for metric in METRICS}
                  for variant in VARIANTS}
    finding = ". ".join(
        f"{label}. {VARIANTS['A']} — {comparison['A'][metric]}, "
        f"{VARIANTS['B'].lower()} — {comparison['B'][metric]}"
        for metric, label in spec.metrics
    ) + "."
    sample_id = sha256(json.dumps([asdict(case) for case in cases],
                                  ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    evidence = (f"Синтетический набор {dataset}, раздел {SPLIT}, категория {spec.category}, "
                f"{len(cases)} запросов, {len(records)} записей. A — {VARIANTS['A'].lower()}, "
                f"B — {VARIANTS['B'].lower()}. Первые пять результатов. "
                f"Контрольная сумма разметки {sample_id[:12]}.")
    return {
        "profile": profile, "criterion": spec.criterion, "finding": finding,
        "caveat": ("Проверка на искусственных примерах без моделей смыслового поиска. "
                   "Вывод применим к этой выборке."),
        "evidence": evidence, "comparison": comparison,
        "dataset": {"name": dataset, "split": SPLIT, "category": spec.category,
                    "records": len(records), "cases": len(cases), "sample_sha256": sample_id},
        "variants": dict(VARIANTS), "followup_profile": spec.followup_profile,
        "followup_gap": spec.followup_gap,
    }
