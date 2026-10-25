"""Compact, deterministic prompt rendering of verified data with provenance tags (FR-M1-03/04).

The block states plainly which numbers are code-measured so the model can cite them and must not
invent others. Same snapshot in -> byte-identical text out (hashing and caching rely on it).
"""

from __future__ import annotations

from decimal import Decimal

from app.core.models import MarketSnapshot

PROVENANCE_NOTE = (
    "All numbers below are MEASURED by code (provenance=live). Do not invent prices or indicator "
    "values; cite these or say you do not know."
)


def fmt(value: Decimal) -> str:
    """Plain decimal text, no scientific notation, no trailing zeros."""
    text = format(value.normalize(), "f")
    return "0" if text in ("-0", "") else text


def render_snapshot_block(snapshot: MarketSnapshot, *, max_candles: int = 12) -> str:
    lines = [
        f"[MARKET SNAPSHOT] {snapshot.instrument} {snapshot.timeframe} | source={snapshot.source}"
        f" | generated_at={snapshot.generated_at.strftime('%Y-%m-%dT%H:%M:%SZ')}"
        f" | session={snapshot.session or 'unknown'} | stale={'yes' if snapshot.stale else 'no'}",
        PROVENANCE_NOTE,
        "data_quality: "
        + ("; ".join(snapshot.degraded_reasons) if snapshot.degraded_reasons else "ok"),
    ]
    if snapshot.candles:
        last = snapshot.candles[-1]
        parts = [f"last_close={fmt(last.close)}"]
        if snapshot.spread is not None:
            parts.append(f"spread={fmt(snapshot.spread)}")
        if snapshot.last_tick_at is not None:
            parts.append(f"last_tick={snapshot.last_tick_at.strftime('%Y-%m-%dT%H:%M:%SZ')}")
        lines.append(" ".join(parts))
    if snapshot.indicators:
        lines.append(
            "indicators[live]: " + " ".join(f"{i.name}={fmt(i.value)}" for i in snapshot.indicators)
        )
    recent = snapshot.candles[-max_candles:]
    if recent:
        lines.append(f"recent candles oldest->newest (time,o,h,l,c,v) n={len(recent)}:")
        lines.extend(
            f"{c.time.strftime('%m-%dT%H:%M')},{fmt(c.open)},{fmt(c.high)},{fmt(c.low)},"
            f"{fmt(c.close)},{fmt(c.volume)}"
            for c in recent
        )
    return "\n".join(lines)
