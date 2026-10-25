"""Who is acting: people versus automation.

Decisions that move real money or change how the system trades (approving a skill change, promoting a strategy to live) need a
person. An actor string looks like ``user:42``; anything that starts with an automation prefix, or is empty, is NOT a person.
"""

from __future__ import annotations

AUTOMATED_ACTORS = ("system", "agent", "llm", "bot", "ai", "service", "cron", "job")


def is_automated(actor: str) -> bool:
    head = actor.strip().lower().split(":", 1)[0]
    return not actor.strip() or head in AUTOMATED_ACTORS
