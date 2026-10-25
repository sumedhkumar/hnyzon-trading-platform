"""MarketSnapshot builder (FR-M1-03/04): verified numbers computed by code, never by a model.

Everything in a snapshot is ``provenance=live`` (measured) and carries how it was obtained. Anything
suspicious becomes a ``degraded_reasons`` entry; ``stale`` is set when cached/old data was served.
"""

from __future__ import annotations

from datetime import datetime

from app.core.enums import Venue
from app.core.instruments import InstrumentMaster
from app.core.interfaces import Clock, MarketDataProvider
from app.core.models import MarketSnapshot
from app.data import indicators as ind
from app.data.errors import DataError
from app.data.market_hours import MarketHours
from app.data.providers.base import resolve_as_of
from app.data.quality import QualityIssue, check_candles, check_tick

KEEP_CANDLES = 60  # recent bars carried in the snapshot (indicators use the full history)


class SnapshotBuilder:
    def __init__(
        self,
        provider: MarketDataProvider,
        clock: Clock,
        hours: MarketHours,
        *,
        venue: Venue,
        master: InstrumentMaster | None = None,
        stale_after_seconds: int = 120,
        history_bars: int = 250,
    ) -> None:
        self._provider = provider
        self._clock = clock
        self._hours = hours
        self._venue = venue
        self._master = master or InstrumentMaster.from_yaml()
        self._stale_after = stale_after_seconds
        self._bars = history_bars

    async def build(
        self, symbol: str, timeframe: str, *, as_of: datetime | None = None
    ) -> MarketSnapshot:
        canonical = self._master.normalize(symbol)
        spec = self._master.resolve(canonical, self._venue)
        calendar = spec.hours_calendar
        now = resolve_as_of(self._clock, as_of)

        candles = await self._provider.ohlcv(canonical, timeframe, self._bars, as_of=as_of)
        if not candles:
            raise DataError(f"no completed bars for {canonical} {timeframe}", missing_input="ohlcv")
        provider_stale = bool(getattr(self._provider, "last_stale", False))

        tick = None
        issues: list[QualityIssue] = []
        try:
            tick = await self._provider.tick(canonical, as_of=as_of)
            provider_stale = provider_stale or bool(getattr(self._provider, "last_stale", False))
        except DataError as exc:
            issues.append(QualityIssue("tick_unavailable", exc.missing_input or "tick"))

        indicators, missing = ind.compute_set(candles)
        atr = next((i.value for i in indicators if i.name == "atr14"), None)
        status = self._hours.status(calendar, now)

        issues += check_candles(
            candles, timeframe, now=now, calendar_id=calendar, hours=self._hours, atr=atr
        )
        if tick is not None:
            issues += check_tick(
                tick,
                now=now,
                stale_after_seconds=self._stale_after,
                market_open=status.open,
                last_close=candles[-1].close,
                atr=atr,
            )

        reasons = [i.render() for i in issues]
        reasons += [f"missing_indicator:{name}" for name in missing]
        if not status.open:
            reasons.append(f"market_closed:{status.reason}")
        if status.note:
            reasons.append(f"calendar_note:{status.note}")
        if not getattr(self._provider, "execution_grade", False):
            reasons.append("research_only_source")
        if provider_stale:
            reasons.append("provider_served_stale_cache")

        stale = provider_stale or any(i.severity == "stale" for i in issues)
        return MarketSnapshot(
            instrument=canonical,
            timeframe=timeframe.upper(),
            generated_at=now,
            source=self._provider.name,
            candles=tuple(candles[-KEEP_CANDLES:]),
            indicators=indicators,
            session=self._hours.session(calendar, now),
            spread=tick.spread if tick is not None else None,
            last_tick_at=tick.time if tick is not None else None,
            stale=stale,
            degraded_reasons=tuple(dict.fromkeys(reasons)),  # de-duplicated, order preserved
        )
