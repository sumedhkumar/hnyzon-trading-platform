"""Deterministic offline providers: a stateless synthetic market and a CSV replayer (FR-M1-01).

``FakeProvider`` derives every bar as a pure function of (seed, symbol, timeframe, bar index) using
integer arithmetic only, so the history up to any ``as_of`` is byte-identical no matter when or how
often it is requested, and generating the last ``n`` bars costs O(n).
"""

from __future__ import annotations

import csv
import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from app.core.enums import Venue
from app.core.instruments import InstrumentMaster
from app.core.interfaces import Clock
from app.core.models import Candle, InstrumentSpec
from app.core.models.ops import Tick
from app.data.errors import DataError
from app.data.providers.base import (
    completed_only,
    last_n,
    resolve_as_of,
    timeframe_delta,
)

ORIGIN = datetime(2025, 1, 1, tzinfo=UTC)
_START_PRICE = {"XAUUSD": "2000", "EURUSD": "1.10000", "BTCUSDT": "60000", "ETHUSDT": "3000"}
_PERIOD = 600  # bars per half cycle of the synthetic trend wave


def _hash_int(*parts: object) -> int:
    digest = hashlib.sha256(":".join(str(p) for p in parts).encode()).digest()
    return int.from_bytes(digest[:8], "big")


class FakeProvider:
    name = "fake"
    execution_grade = True  # deterministic test double; sizing tests rely on it

    def __init__(
        self,
        clock: Clock,
        *,
        seed: int = 7,
        master: InstrumentMaster | None = None,
        venue: Venue = Venue.MT5,
    ) -> None:
        self._clock = clock
        self._seed = seed
        self._master = master or InstrumentMaster.from_yaml()
        self._venue = venue

    def _spec(self, canonical: str) -> InstrumentSpec:
        """Preferred venue's spec, else whichever venue lists the instrument (a fake serves all)."""
        venues = self._master.venues_for(canonical)
        venue = self._venue if self._venue in venues else venues[0]
        return self._master.resolve(canonical, venue)

    def _close_ticks(self, canonical: str, timeframe: str, base: int, i: int) -> int:
        phase = i % (2 * _PERIOD)
        tri = abs(phase - _PERIOD)  # 0..PERIOD triangle wave
        amp = max(1, base * 3 // 100)
        noise_k = max(1, base // 1000)
        noise = _hash_int(self._seed, canonical, timeframe, i) % (2 * noise_k + 1) - noise_k
        return max(1, base + (amp * tri) // _PERIOD - amp // 2 + noise)

    def _bars(self, canonical: str, timeframe: str, limit: datetime, n: int) -> list[Candle]:
        spec = self._spec(canonical)
        tf = timeframe_delta(timeframe)
        step = int(tf.total_seconds())
        tick = spec.tick_size
        base = int(Decimal(_START_PRICE.get(canonical, "100")) / tick)
        origin = int(ORIGIN.timestamp())
        last_closed = (int(limit.timestamp()) - origin) // step - 1  # bar that closed by `limit`
        out: list[Candle] = []
        for i in range(max(0, last_closed - n + 1), last_closed + 1):
            open_t = self._close_ticks(canonical, timeframe, base, i - 1)
            close_t = self._close_ticks(canonical, timeframe, base, i)
            wick_h = _hash_int(self._seed, canonical, "h", i) % max(2, base // 500)
            wick_l = _hash_int(self._seed, canonical, "l", i) % max(2, base // 500)
            high_t = max(open_t, close_t) + wick_h
            low_t = max(1, min(open_t, close_t) - wick_l)
            out.append(
                Candle(
                    time=datetime.fromtimestamp(origin + i * step, UTC),
                    open=open_t * tick,
                    high=high_t * tick,
                    low=low_t * tick,
                    close=close_t * tick,
                    volume=Decimal(50 + _hash_int(self._seed, canonical, "v", i) % 450),
                )
            )
        return out

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> Sequence[Candle]:
        if n < 1:
            raise ValueError("n must be >= 1")
        limit = resolve_as_of(self._clock, as_of)
        return self._bars(self._master.normalize(symbol), timeframe, limit, n)

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick:
        limit = resolve_as_of(self._clock, as_of)  # replay-capable: historical ticks are allowed
        canonical = self._master.normalize(symbol)
        spec = self._spec(canonical)
        bars = self._bars(canonical, "M1", limit, 1)
        if not bars:
            raise DataError(f"no data for {canonical} before {limit}", missing_input="tick")
        mid = bars[-1].close
        half = spec.tick_size * 2
        return Tick(
            instrument=canonical, bid=max(spec.tick_size, mid - half), ask=mid + half, time=limit
        )

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        return self._spec(self._master.normalize(symbol))


class CsvReplayProvider:
    """Replays recorded candles: CSV columns ``time,open,high,low,close,volume`` (UTC ISO times).

    One file per ``<canonical>_<timeframe>.csv`` inside ``directory`` (``:`` becomes ``_``).
    """

    name = "csv_replay"
    execution_grade = False  # historical research data

    def __init__(
        self,
        directory: Path,
        clock: Clock,
        *,
        master: InstrumentMaster | None = None,
        venue: Venue = Venue.MT5,
    ) -> None:
        self._dir = directory
        self._clock = clock
        self._master = master or InstrumentMaster.from_yaml()
        self._venue = venue
        self._cache: dict[tuple[str, str], list[Candle]] = {}

    def _load(self, canonical: str, timeframe: str) -> list[Candle]:
        key = (canonical, timeframe.upper())
        if key not in self._cache:
            path = self._dir / f"{canonical.replace(':', '_')}_{timeframe.upper()}.csv"
            if not path.is_file():
                raise DataError(f"missing replay file {path.name}", missing_input=path.name)
            with path.open(newline="", encoding="utf-8") as fh:
                rows = [
                    Candle(
                        time=datetime.fromisoformat(r["time"]).astimezone(UTC),
                        open=Decimal(r["open"]),
                        high=Decimal(r["high"]),
                        low=Decimal(r["low"]),
                        close=Decimal(r["close"]),
                        volume=Decimal(r.get("volume") or 0),
                    )
                    for r in csv.DictReader(fh)
                ]
            self._cache[key] = rows
        return self._cache[key]

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> Sequence[Candle]:
        canonical = self._master.normalize(symbol)
        limit = resolve_as_of(self._clock, as_of)
        return last_n(completed_only(self._load(canonical, timeframe), timeframe, limit), n)

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick:
        canonical = self._master.normalize(symbol)
        spec = self._master.resolve(canonical, self._venue)
        limit = resolve_as_of(self._clock, as_of)
        bars = completed_only(self._load(canonical, "M1"), "M1", limit)
        if not bars:
            raise DataError(f"no replay data before {limit}", missing_input="tick")
        last = bars[-1]
        bar_end = last.time + timedelta(minutes=1)
        return Tick(
            instrument=canonical,
            bid=last.close,
            ask=last.close + spec.tick_size,
            time=min(bar_end, limit),
        )

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        return self._master.resolve(self._master.normalize(symbol), self._venue)
