"""Turn heterogeneous trigger inputs into one ``NormalizedSignal`` (FR-M2-01/03).

Accepted inputs: TradingView alert JSON, the documented generic JSON schema (also what an MQL5 EA
posts), manual requests, and scheduler/rule/scanner events. See docs/webhooks.md for the contract.

Nothing here trusts the sender: the symbol must resolve through the instrument master, timeframe and
direction come from closed vocabularies, secrets are scrubbed from the stored ``raw`` payload, and
anything unusable is rejected with a machine-readable reason (never guessed).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.core.enums import Side, TriggerSource
from app.core.errors import HnyzonError, UnknownInstrumentError
from app.core.instruments import InstrumentMaster
from app.data.providers.base import supported_timeframes, timeframe_delta

MAX_RAW_BYTES = 16 * 1024
_SECRET_KEYS = re.compile(
    r"(token|passphrase|secret|password|api[_-]?key|signature)", re.IGNORECASE
)

# TradingView {{interval}} values -> our timeframe names
_TV_INTERVAL = {
    "1": "M1", "3": "M3", "5": "M5", "15": "M15", "30": "M30", "60": "H1", "120": "H2",
    "240": "H4", "360": "H6", "720": "H12", "D": "D1", "1D": "D1", "W": "W1", "1W": "W1",
}  # fmt: skip
_DIRECTIONS = {
    "buy": Side.BUY, "long": Side.BUY, "enter_long": Side.BUY, "entry_long": Side.BUY,
    "sell": Side.SELL, "short": Side.SELL, "enter_short": Side.SELL, "entry_short": Side.SELL,
}  # fmt: skip
_IGNORED_ACTIONS = {"close", "exit", "flat", "close_long", "close_short", "exit_long", "exit_short",
                    "sell_to_close", "buy_to_cover", "cancel", "none", "neutral"}  # fmt: skip


class TriggerRejectedError(HnyzonError):
    """The payload is syntactically fine but unusable. HTTP 422 with ``reason``."""

    code = "trigger_rejected"
    status = 422

    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__(message or reason, missing_input=reason)
        self.reason = reason


@dataclass(frozen=True)
class NormalizedSignal:
    strategy_ref: str
    instrument: str
    timeframe: str
    direction: Side | None
    bar_time: datetime
    source: TriggerSource
    raw: dict[str, Any] = field(default_factory=dict)
    bar_time_derived: bool = False
    ignored: str | None = None  # e.g. "unsupported_action:close": acknowledged, not processed


def scrub(value: Any) -> Any:
    """Recursively drop secret-looking keys before a payload is stored or logged."""
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items() if not _SECRET_KEYS.search(str(k))}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value


def bounded_raw(payload: dict[str, Any]) -> dict[str, Any]:
    clean = scrub(payload)
    encoded = json.dumps(clean, default=str)
    if len(encoded.encode()) <= MAX_RAW_BYTES:
        return dict(clean)
    return {"_raw_truncated": True, "keys": sorted(str(k) for k in clean)[:50]}


def floor_to_timeframe(ts: datetime, timeframe: str) -> datetime:
    step = int(timeframe_delta(timeframe).total_seconds())
    return datetime.fromtimestamp(int(ts.timestamp()) // step * step, UTC)


def parse_timeframe(raw: object) -> str:
    text = str(raw).strip().upper()
    if text in _TV_INTERVAL:
        return _TV_INTERVAL[text]
    if text in supported_timeframes():
        return text
    raise TriggerRejectedError("unknown_timeframe", f"timeframe {raw!r} is not supported")


def parse_direction(raw: object) -> Side | None:
    """None means 'no direction' (a pure setup alert). Exit-type actions raise IgnoredAction."""
    if raw is None or str(raw).strip() == "":
        return None
    text = str(raw).strip().lower().replace(" ", "_").replace("-", "_")
    if text in _IGNORED_ACTIONS:
        raise _Ignored(f"unsupported_action:{text}")
    try:
        return _DIRECTIONS[text]
    except KeyError:
        raise TriggerRejectedError(
            "bad_direction", f"direction {raw!r} is not recognised"
        ) from None


class _Ignored(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def parse_time(raw: object) -> datetime:
    if isinstance(raw, int | float):
        return datetime.fromtimestamp(float(raw) / (1000 if raw > 1e11 else 1), UTC)
    text = str(raw).strip()
    if text.isdigit():
        return parse_time(int(text))
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise TriggerRejectedError("bad_time", f"time {raw!r} is not ISO-8601 or epoch") from None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)


def _first(payload: dict[str, Any], *names: str) -> Any:
    for n in names:
        if n in payload and payload[n] not in (None, ""):
            return payload[n]
    return None


def _symbol(master: InstrumentMaster, raw: object) -> str:
    try:
        return master.normalize(str(raw))
    except UnknownInstrumentError:
        raise TriggerRejectedError(
            "unknown_instrument", f"symbol {raw!r} is not a known instrument"
        ) from None


def parse_body(body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise TriggerRejectedError("invalid_json", "body is not valid JSON") from None
    if not isinstance(payload, dict):
        raise TriggerRejectedError("invalid_json", "body must be a JSON object")
    return payload


def _build(
    payload: dict[str, Any], master: InstrumentMaster, now: datetime, source: TriggerSource
) -> NormalizedSignal:
    strategy = _first(payload, "strategy", "strategy_id", "strategy_name")
    if strategy is None:
        raise TriggerRejectedError("missing_field:strategy", "field 'strategy' is required")
    ticker = _first(payload, "instrument", "ticker", "symbol")
    if ticker is None:
        raise TriggerRejectedError(
            "missing_field:instrument", "field 'instrument' (or 'ticker') is required"
        )
    interval = _first(payload, "timeframe", "interval", "tf")
    if interval is None:
        raise TriggerRejectedError(
            "missing_field:timeframe", "field 'timeframe' (or 'interval') is required"
        )
    instrument = _symbol(master, ticker)
    timeframe = parse_timeframe(interval)
    ignored: str | None = None
    direction: Side | None = None
    try:
        direction = parse_direction(_first(payload, "direction", "action", "side", "order_action"))
    except _Ignored as skip:
        ignored = skip.reason
    time_raw = _first(payload, "bar_time", "time", "timestamp")
    derived = time_raw is None
    bar_time = (
        floor_to_timeframe(now, timeframe)
        if derived
        else floor_to_timeframe(parse_time(time_raw), timeframe)
    )
    if not derived and bar_time > now + timeframe_delta(timeframe):
        raise TriggerRejectedError("bad_time", "bar_time is in the future")
    return NormalizedSignal(
        strategy_ref=str(strategy), instrument=instrument, timeframe=timeframe, direction=direction,
        bar_time=bar_time, source=source, raw=bounded_raw(payload), bar_time_derived=derived,
        ignored=ignored,
    )  # fmt: skip


def normalize_webhook(body: bytes, master: InstrumentMaster, now: datetime) -> NormalizedSignal:
    """TradingView alert JSON, the generic schema, or an MQL5 EA payload (same field vocabulary)."""
    return _build(parse_body(body), master, now, TriggerSource.WEBHOOK)


def normalize_manual(
    payload: dict[str, Any], master: InstrumentMaster, now: datetime
) -> NormalizedSignal:
    """A user pressing 'run now': bar_time is the exact second so distinct clicks are distinct events."""
    signal = _build({**payload, "bar_time": payload.get("bar_time") or now.isoformat()}, master, now,
                    TriggerSource.MANUAL)  # fmt: skip
    return NormalizedSignal(
        strategy_ref=signal.strategy_ref, instrument=signal.instrument, timeframe=signal.timeframe,
        direction=signal.direction, bar_time=now.replace(microsecond=0), source=TriggerSource.MANUAL,
        raw=signal.raw, ignored=signal.ignored,
    )  # fmt: skip


def normalize_scheduled(
    strategy_ref: str, instrument: str, timeframe: str, fire_time: datetime, master: InstrumentMaster,
    *, source: TriggerSource = TriggerSource.CRON, direction: Side | None = None,
    raw: dict[str, Any] | None = None,
) -> NormalizedSignal:  # fmt: skip
    """Cron / rule / scanner events: bar_time is the scheduled bar so re-runs deduplicate."""
    tf = parse_timeframe(timeframe)
    return NormalizedSignal(
        strategy_ref=strategy_ref, instrument=_symbol(master, instrument), timeframe=tf,
        direction=direction, bar_time=floor_to_timeframe(fire_time, tf), source=source,
        raw=bounded_raw(raw or {}),
    )  # fmt: skip


def dedupe_key(strategy_id: object, signal: NormalizedSignal) -> str:
    """(strategy, instrument, direction, bar_time): one signal fires once (FR-M2-04)."""
    direction = signal.direction.value if signal.direction else "-"
    return f"{strategy_id}|{signal.instrument}|{direction}|{signal.bar_time.isoformat()}"
