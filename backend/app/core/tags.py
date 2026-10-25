"""Order/position tagging shared by risk, executor and adapters (FR-M7-06).

Only positions carrying a system tag are ever managed, reconciled or closed by the kill switch; the user's
manual trades on the same account are left strictly alone.
"""

from __future__ import annotations

import hashlib
import uuid

SYSTEM_TAG_PREFIX = "hnyzon:"
MT5_MAGIC_BASE = 0x4000_0000
MT5_MAGIC_MASK = 0x03FF_FFFF  # 26 bits of the strategy id; always inside int32


def strategy_tag(strategy_id: uuid.UUID) -> str:
    return f"{SYSTEM_TAG_PREFIX}{strategy_id.hex[:8]}"


def is_system_tag(tag: str) -> bool:
    return tag.startswith(SYSTEM_TAG_PREFIX)


def mt5_magic(strategy_id: uuid.UUID) -> int:
    """Stable magic number per strategy (MT5 identifies EA positions by magic, not by free text)."""
    return MT5_MAGIC_BASE + (int(strategy_id.hex[:8], 16) & MT5_MAGIC_MASK)


def is_mt5_system_magic(magic: int) -> bool:
    return MT5_MAGIC_BASE <= magic <= MT5_MAGIC_BASE + MT5_MAGIC_MASK


def venue_client_id(idempotency_key: str, venue: str, strategy_id: uuid.UUID | None = None) -> str:
    """Deterministic, venue-length-safe client order id derived from the idempotency key.

    The same inputs always map to the same id, so ``order_by_client_id`` can find an order we may or may not
    have placed. Bybit and Dhan carry no per-position tag, so the strategy's 8-hex prefix is embedded in the
    client id and read back with ``strategy_prefix_from_client_id`` (positions are attributed through the
    order that opened them). Limits: Bybit orderLinkId 36, Dhan correlationId 30 (we use 25), MT5 comment 31.
    """
    digest = hashlib.sha256(idempotency_key.encode()).hexdigest()
    s8 = strategy_id.hex[:8] if strategy_id is not None else "0" * 8
    if venue == "bybit":
        return f"hz-{s8}-{digest[:24]}"
    if venue == "dhan":
        return f"hz{s8}{digest[:15]}"
    if venue == "mt5":
        return f"hz{digest[:27]}"
    return f"hz-{digest[:40]}"


def strategy_prefix_from_client_id(client_id: str, venue: str) -> str | None:
    """The strategy 8-hex prefix embedded by ``venue_client_id`` (None for ids we did not create)."""
    if (
        venue == "bybit"
        and len(client_id) == 36
        and client_id.startswith("hz-")
        and client_id[11] == "-"
    ):
        s8 = client_id[3:11]
    elif venue == "dhan" and len(client_id) == 25 and client_id.startswith("hz"):
        s8 = client_id[2:10]
    else:
        return None
    return s8 if all(c in "0123456789abcdef" for c in s8) else None


def mt5_position_tag(magic: int) -> str:
    """MT5 positions carry a magic number; 26 bits of the strategy id survive in it."""
    return f"{SYSTEM_TAG_PREFIX}m{magic:08x}"


def mt5_magic_from_tag(tag: str) -> int | None:
    body = tag.removeprefix(SYSTEM_TAG_PREFIX)
    if tag.startswith(SYSTEM_TAG_PREFIX) and len(body) == 9 and body[0] == "m":
        try:
            return int(body[1:], 16)
        except ValueError:
            return None
    return None


def tag_matches_strategy(tag: str, strategy_id: uuid.UUID) -> bool:
    """True when ``tag`` (either ``hnyzon:<8hex>`` or the MT5 ``hnyzon:m<magic>`` form) belongs to the strategy."""
    if not is_system_tag(tag):
        return False
    magic = mt5_magic_from_tag(tag)
    if magic is not None:
        return magic == mt5_magic(strategy_id)
    return tag == strategy_tag(strategy_id)


def idempotency_key_for(decision_id: uuid.UUID, attempt: int = 0) -> str:
    """One decision => one key. ``attempt`` exists only for an operator-approved re-send after a confirmed miss."""
    return f"dec-{decision_id.hex}" if attempt == 0 else f"dec-{decision_id.hex}-r{attempt}"
