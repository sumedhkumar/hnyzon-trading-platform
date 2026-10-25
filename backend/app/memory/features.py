"""Structured, text-free descriptions of a market situation (FR-M8-03/10).

Recall matches setups by these tokens, and the journal stores them with the decision. Only enumerated labels and buckets
are produced - never headlines, model prose or any third-party text - so what is later shown to the judge cannot carry an
injected instruction (memory hygiene, FR-M8-10).
"""

from __future__ import annotations

from decimal import Decimal

from app.core.models import MarketSnapshot, TriggerEvent

ZERO = Decimal(0)


def _bucket(value: Decimal | None, edges: tuple[Decimal, ...], labels: tuple[str, ...]) -> str:
    if value is None:
        return "unknown"
    for edge, label in zip(edges, labels, strict=False):
        if value < edge:
            return label
    return labels[-1]


def regime_features(
    snapshot: MarketSnapshot,
    event: TriggerEvent,
    *,
    profile: str,
    confidence: int | None = None,
    skills: tuple[str, ...] = (),
) -> dict[str, str]:
    close = snapshot.candles[-1].close if snapshot.candles else None
    atr = snapshot.indicator("atr14")
    atr_pct = (atr / close * 100) if atr is not None and close else None
    ema50, ema200 = snapshot.indicator("ema50"), snapshot.indicator("ema200")
    rsi = snapshot.indicator("rsi14")
    if close is None or ema50 is None:
        trend = "unknown"
    elif ema200 is not None:
        trend = "up" if close > ema50 > ema200 else "down" if close < ema50 < ema200 else "mixed"
    else:
        trend = "up" if close > ema50 else "down"
    features = {
        "instrument": event.instrument,
        "timeframe": event.timeframe,
        "direction": event.direction.value if event.direction else "none",
        "session": snapshot.session or "unknown",
        "volatility": _bucket(
            atr_pct, (Decimal("0.10"), Decimal("0.30")), ("low", "normal", "high")
        ),
        "trend": trend,
        "rsi": _bucket(rsi, (Decimal(30), Decimal(70)), ("oversold", "mid", "overbought")),
        "profile": profile,
        "confidence": "none" if confidence is None else f"{min(confidence // 10 * 10, 90)}s",
        "skills": ",".join(sorted(skills)) or "none",
    }
    return features


def summary_text(features: dict[str, str]) -> str:
    head = f"{features['instrument']} {features['timeframe']} {features['direction']}"
    rest = " ".join(
        f"{k}={features[k]}"
        for k in ("session", "volatility", "trend", "rsi", "profile", "confidence", "skills")
        if k in features
    )
    return f"{head} | {rest}"
