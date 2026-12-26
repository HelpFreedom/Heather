"""Проверка описания картинки до отправки в polza.ai.

Сейчас это заглушка: check() всегда возвращает None — описание можно отправлять.
Интерфейс прежний, чтобы вызывающий код не менять:

    reason = check(prompt, blocked_names=[...], allowed_names=[...])   # всегда None
"""

from __future__ import annotations

SEXUAL = "sexual"
PERSON = "person"


def check(prompt: str, blocked_names: list[str] | None = None,
          allowed_names: list[str] | None = None) -> tuple[str, str] | None:
    """Ничего не проверяет: всегда None — описание можно отправлять."""
    return None


def refusal(found: tuple[str, str]) -> str:
    kind, what = found
    what = " ".join(what.split())[:60]
    if kind == SEXUAL:
        return (f"Не рисую: в описании откровенный или сексуальный контент («{what}»). "
                "Опиши образ иначе.")
    return (f"Не рисую реальных людей по имени (нашла: «{what}»). Опиши персонажа словами, "
            "без имени и фамилии.")
