"""Bybit v5 broker adapter (USDT linear perpetuals, one-way position mode).

API facts used (docs: bybit-exchange.github.io/docs/v5): HMAC-SHA256 signature over
``timestamp + api_key + recv_window + (query string | JSON body)``; ``orderLinkId`` (<= 36 chars) is the
client order id; SL/TP are attached to the entry order (``tpslMode=Full``); positions have no id in one-way mode,
so the symbol IS the position id; positions carry no tag, so they are attributed through the ``orderLinkId``
of the execution that opened them (``hz-<strategy8>-...``, see ``app.core.tags``).

Environments are derived from the base URL (mainnet = LIVE, demo/testnet = DEMO) and re-checked against the
declared environment at construction, so a LIVE key can never be wired to a DEMO badge or vice versa.
Keys that can WITHDRAW are refused by ``verify_credentials`` (FR-M7-12: trade-only keys).

NOT live-verified in this repository (needs credentials); ``scripts/live_smoke_bybit.py`` is the check.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

import httpx

from app.brokers.base import (
    KNOWN_TAG,
    NIL,
    Credentials,
    KnownPositions,
    classify_transport,
    mask_account,
    plain,
    stable_uuid,
)
from app.brokers.errors import (
    BrokerAuthError,
    BrokerRateLimited,
    BrokerRejected,
    BrokerUnavailable,
    EnvironmentMismatchError,
    UnknownOutcome,
)
from app.brokers.history import CloseInfo
from app.core.enums import Environment, OrderState, Side, Venue
from app.core.instruments import InstrumentMaster
from app.core.interfaces import Clock
from app.core.logging import get_logger
from app.core.models import AccountState, InstrumentSpec, Order, OrderIntent, Position
from app.core.models.ops import CloseResult, HealthStatus, Tick
from app.core.tags import is_system_tag, strategy_prefix_from_client_id, venue_client_id
from app.data.http import make_client
from app.risk.sizing import floor_to

log = get_logger(__name__)
D = Decimal
ZERO = D(0)

MAINNET = "https://api.bybit.com"
TESTNET = "https://api-testnet.bybit.com"
DEMO = "https://api-demo.bybit.com"
ENVIRONMENT_OF_URL = {MAINNET: Environment.LIVE, TESTNET: Environment.DEMO, DEMO: Environment.DEMO}
RECV_WINDOW = "5000"

_STATE = {
    "New": OrderState.ACKED,
    "Created": OrderState.ACKED,
    "Untriggered": OrderState.ACKED,
    "PartiallyFilled": OrderState.PARTIAL,
    "Filled": OrderState.FILLED,
    "Cancelled": OrderState.CANCELLED,
    "PartiallyFilledCanceled": OrderState.CANCELLED,
    "Deactivated": OrderState.CANCELLED,
    "Rejected": OrderState.REJECTED,
}
_OPEN = ("New", "Created", "Untriggered", "PartiallyFilled")
_INSUFFICIENT = {110004, 110007, 110012, 110044, 110045, 110052, 110053, 140007}
_RATE_LIMIT = {10006, 10018}
_AUTH = {10003, 10004, 10005, 10007, 10010, 10024, 33004}
_AMBIGUOUS = {10000, 10016, 10019}  # server timeout / service restarting: the order may exist
_DUPLICATE_LINK = {110072}
_NOT_MODIFIED = {34040}
_NO_ORDER = {110001}
_NO_POSITION = {110017, 110009}
Sleep = Callable[[float], Awaitable[None]]


def _ms(clock: Clock) -> str:
    return str(int(clock.now().timestamp() * 1000))


def _dt(ms: Any, fallback: datetime) -> datetime:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=UTC)
    except (TypeError, ValueError, OverflowError):
        return fallback


def _dec(value: Any) -> Decimal:
    try:
        return D(str(value)) if value not in (None, "") else ZERO
    except Exception:
        return ZERO


class BybitBroker:
    venue = "bybit"

    def __init__(
        self,
        clock: Clock,
        credentials: Credentials,
        *,
        environment: Environment,
        base_url: str = MAINNET,
        tenant_id: uuid.UUID = NIL,
        master: InstrumentMaster | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        known_positions: KnownPositions | None = None,
        category: str = "linear",
        fill_polls: int = 3,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        derived = ENVIRONMENT_OF_URL.get(base_url.rstrip("/"))
        if derived is None or derived is not environment:
            raise EnvironmentMismatchError(
                f"base url {base_url!r} does not belong to environment {environment.value}",
                missing_input="bybit_environment",
            )
        self._clock, self._creds, self.environment = clock, credentials, environment
        self._tenant = tenant_id
        self._master = master or InstrumentMaster.from_yaml()
        self._client = make_client(base_url=base_url.rstrip("/"), transport=transport)
        self._known = known_positions
        self._category, self._fill_polls, self._sleep = category, fill_polls, sleep
        self._uid: str | None = None

    def __repr__(self) -> str:
        return f"BybitBroker(environment={self.environment.value})"

    async def aclose(self) -> None:
        await self._client.aclose()

    # ---- transport ------------------------------------------------------------------------------
    async def _signed(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        order_affecting: bool = False,
    ) -> dict[str, Any]:
        creds = await self._creds.get()
        key, secret = creds.get("api_key", ""), creds.get("api_secret", "")
        if not key or not secret:
            raise BrokerAuthError("bybit credentials are not configured")
        ts = _ms(self._clock)
        if method == "GET":
            payload = urlencode(params or {})
            url = f"{path}?{payload}" if payload else path
            content: str | None = None
        else:
            payload = json.dumps(body or {}, separators=(",", ":"))
            url, content = path, payload
        signature = hmac.new(
            secret.encode(), f"{ts}{key}{RECV_WINDOW}{payload}".encode(), hashlib.sha256
        ).hexdigest()
        headers = {
            "X-BAPI-API-KEY": key, "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": RECV_WINDOW,
            "X-BAPI-SIGN": signature, "Content-Type": "application/json",
        }  # fmt: skip
        attempts = 3 if method == "GET" else 1  # reads are safe to retry; writes never are
        for attempt in range(attempts):
            try:
                response = await self._client.request(method, url, content=content, headers=headers)
            except httpx.HTTPError as exc:
                if attempt + 1 < attempts:
                    await self._sleep(0.2 * (attempt + 1))
                    continue
                raise classify_transport(exc, order_affecting=order_affecting) from None
            if response.status_code >= 500 and method == "GET" and attempt + 1 < attempts:
                await self._sleep(0.2 * (attempt + 1))
                continue
            return self._parse(response, order_affecting=order_affecting)
        raise BrokerUnavailable(
            "the broker did not answer"
        )  # pragma: no cover - loop always returns

    async def _public(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await self._client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise classify_transport(exc, order_affecting=False) from None
        return self._parse(response, order_affecting=False)

    def _parse(self, response: httpx.Response, *, order_affecting: bool) -> dict[str, Any]:
        status = response.status_code
        if status in (401, 403):
            raise BrokerAuthError("bybit refused the credentials or the source IP")
        if status == 429:
            raise BrokerRateLimited("bybit rate limit hit", retry_after=1.0)
        if status >= 500:
            if order_affecting:
                raise UnknownOutcome(f"bybit answered HTTP {status}; outcome unknown")
            raise BrokerUnavailable(f"bybit answered HTTP {status}")
        try:
            body = response.json()
        except ValueError:
            if order_affecting:
                raise UnknownOutcome("bybit sent an unreadable answer; outcome unknown") from None
            raise BrokerUnavailable("bybit sent an unreadable answer") from None
        if not isinstance(body, dict):
            raise BrokerUnavailable("bybit sent an unexpected answer")
        code = body.get("retCode")
        if code == 0:
            return body
        self._raise_for_code(
            int(code) if isinstance(code, int) else -1, str(body.get("retMsg", ""))
        )
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _raise_for_code(code: int, msg: str) -> None:
        low = msg.lower()
        if code in _AUTH:
            raise BrokerAuthError(f"bybit rejected the credentials (code {code})")
        if code in _RATE_LIMIT:
            raise BrokerRateLimited("bybit rate limit hit", retry_after=1.0)
        if code in _AMBIGUOUS:
            raise UnknownOutcome(f"bybit could not confirm the request (code {code})")
        if code in _INSUFFICIENT or "insufficient" in low or "not enough" in low:
            raise BrokerRejected("insufficient_margin")
        if code in _NO_ORDER:
            raise BrokerRejected("unknown_order")
        if code in _NO_POSITION:
            raise BrokerRejected("unknown_position")
        if any(
            w in low for w in ("stoploss", "takeprofit", "stop loss", "take profit", "sl ", "tp ")
        ):
            raise BrokerRejected("invalid_stops")
        if "qty" in low or "quantity" in low or ("min" in low and "notional" in low):
            raise BrokerRejected("invalid_quantity")
        if "trading is disabled" in low or "symbol invalid" in low:
            raise BrokerRejected("trading_disabled")
        raise BrokerRejected(f"venue_{code}", f"Bybit refused the request (code {code}).")

    # ---- instruments ----------------------------------------------------------------------------
    def _spec(self, symbol: str) -> InstrumentSpec:
        return self._master.resolve(self._master.normalize(symbol), Venue.BYBIT)

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        return self._spec(symbol)

    def _canonical(self, venue_symbol: str) -> str:
        return self._master.to_canonical(Venue.BYBIT, venue_symbol)

    # ---- market data / account ------------------------------------------------------------------
    async def quote(self, symbol: str) -> Tick:
        spec = self._spec(symbol)
        body = await self._public(
            "/v5/market/tickers", {"category": self._category, "symbol": spec.venue_symbol}
        )
        rows = body.get("result", {}).get("list") or []
        if not rows:
            raise BrokerUnavailable(f"no quote for {symbol}")
        row = rows[0]
        bid, ask = _dec(row.get("bid1Price")), _dec(row.get("ask1Price"))
        if bid <= 0 or ask <= 0 or bid > ask:
            raise BrokerUnavailable(f"bybit returned an unusable book for {symbol}")
        return Tick(
            instrument=spec.canonical,
            bid=bid,
            ask=ask,
            time=_dt(body.get("time"), self._clock.now()),
        )

    async def _identity(self) -> dict[str, Any]:
        body = await self._signed("GET", "/v5/user/query-api")
        return body.get("result", {}) or {}

    async def verify_credentials(self) -> str:
        """Link-time check (FR-M7-12): trade-only key, right environment. Returns the masked account ref."""
        info = await self._identity()
        perms = info.get("permissions", {}) or {}
        flat = {str(p).lower() for v in perms.values() if isinstance(v, list) for p in v}
        if "withdraw" in flat:
            raise BrokerAuthError(
                "this API key can withdraw funds; create a trade-only key (no Withdraw permission) and link that"
            )
        if info.get("readOnly") == 1:
            raise BrokerAuthError(
                "this API key is read-only; trading needs the Contract Trade permission"
            )
        if not perms.get("ContractTrade"):
            raise BrokerAuthError("this API key lacks the Contract Trade permission")
        self._uid = str(info.get("userID") or info.get("id") or "")
        return mask_account("bybit", self._uid)

    async def account(self) -> AccountState:
        if self._uid is None:
            info = await self._identity()
            self._uid = str(info.get("userID") or info.get("id") or "")
        wallet = await self._signed(
            "GET", "/v5/account/wallet-balance", params={"accountType": "UNIFIED"}
        )
        rows = wallet.get("result", {}).get("list") or []
        if not rows:
            raise BrokerUnavailable("bybit returned no wallet")
        acct = rows[0]
        equity = _dec(acct.get("totalEquity"))
        balance = _dec(acct.get("totalWalletBalance"))
        free = _dec(acct.get("totalAvailableBalance"))
        floating = _dec(acct.get("totalPerpUPL"))
        start_ms = int(
            self._clock.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
        )
        realized = await self._realized_since(start_ms)
        return AccountState(
            account_ref=mask_account("bybit", self._uid), venue=Venue.BYBIT, environment=self.environment,
            currency="USDT", equity=equity, balance=balance, day_start_balance=balance - realized,
            realized_pnl_today=realized, floating_pnl=floating, free_margin=free, as_of=self._clock.now(),
        )  # fmt: skip

    async def _realized_since(self, start_ms: int) -> Decimal:
        body = await self._signed(
            "GET", "/v5/position/closed-pnl",
            params={"category": self._category, "startTime": start_ms, "limit": 100},
        )  # fmt: skip
        return sum(
            (_dec(r.get("closedPnl")) for r in body.get("result", {}).get("list") or []), ZERO
        )

    async def healthcheck(self) -> HealthStatus:
        now = self._clock.now()
        try:
            await self._public("/v5/market/time", {})
            await self._identity()
        except Exception as exc:
            return HealthStatus(ok=False, detail=type(exc).__name__, checked_at=now)
        return HealthStatus(ok=True, detail=f"bybit {self.environment.value}", checked_at=now)

    # ---- orders ---------------------------------------------------------------------------------
    def _order(self, row: dict[str, Any], *, intent: OrderIntent | None = None) -> Order:
        now = self._clock.now()
        qty = _dec(row.get("qty"))
        filled = min(_dec(row.get("cumExecQty")), qty)
        avg = _dec(row.get("avgPrice"))
        state = _STATE.get(str(row.get("orderStatus")), OrderState.ACKED)
        link = str(row.get("orderLinkId") or "")
        symbol = str(row.get("symbol"))
        reduce = bool(row.get("reduceOnly"))
        return Order(
            id=intent.id if intent else stable_uuid("bybit", link or row.get("orderId")),
            tenant_id=intent.tenant_id if intent else self._tenant,
            intent_id=intent.id if intent else stable_uuid("bybit-intent", link or row.get("orderId")),
            venue_order_id=str(row.get("orderId")), instrument=self._canonical(symbol),
            side=Side.BUY if row.get("side") == "Buy" else Side.SELL,
            qty=qty if qty > 0 else D("0.00000001"), filled_qty=filled,
            state=state, reject_reason=str(row.get("rejectReason")) if state is OrderState.REJECTED else None,
            client_order_id=link or None, avg_fill_price=avg if filled > 0 and avg > 0 else None,
            position_id=symbol if filled > 0 and not reduce else None,
            created_at=_dt(row.get("createdTime"), now), updated_at=_dt(row.get("updatedTime"), now),
        )  # fmt: skip

    def _check_quantity(self, qty: Decimal, spec: InstrumentSpec) -> None:
        if qty < spec.min_qty or qty > spec.max_qty or qty != floor_to(qty, spec.lot_step):
            raise BrokerRejected("invalid_quantity")

    async def place_order(self, intent: OrderIntent) -> Order:
        if intent.environment is not self.environment:
            raise BrokerRejected("environment_mismatch")
        spec = self._spec(intent.instrument)
        self._check_quantity(intent.qty, spec)
        link = venue_client_id(intent.idempotency_key, "bybit", intent.strategy_id)
        payload: dict[str, Any] = {
            "category": self._category, "symbol": spec.venue_symbol,
            "side": "Buy" if intent.side is Side.BUY else "Sell", "orderType": "Market",
            "qty": plain(intent.qty), "orderLinkId": link, "positionIdx": 0, "tpslMode": "Full",
            "stopLoss": plain(floor_to(intent.sl, spec.tick_size)), "slTriggerBy": "LastPrice",
        }  # fmt: skip
        if intent.tp is not None:
            payload["takeProfit"] = plain(floor_to(intent.tp, spec.tick_size))
            payload["tpTriggerBy"] = "LastPrice"
        try:
            body = await self._signed(
                "POST", "/v5/order/create", body=payload, order_affecting=True
            )
        except BrokerRejected as exc:
            if exc.reason.startswith("venue_") and exc.reason.removeprefix("venue_") in {
                str(c) for c in _DUPLICATE_LINK
            }:
                existing = await self.order_by_client_id(link)
                if existing is not None:
                    return existing  # idempotent re-send: the venue already has this order
            raise
        order_id = str(body.get("result", {}).get("orderId", ""))
        row = await self._await_fill(order_id, link)
        return self._order(row or {"orderId": order_id, "orderLinkId": link, "symbol": spec.venue_symbol,
                                  "side": payload["side"], "qty": payload["qty"], "orderStatus": "New"}, intent=intent)  # fmt: skip

    async def _await_fill(self, order_id: str, link: str) -> dict[str, Any] | None:
        row: dict[str, Any] | None = None
        for i in range(self._fill_polls):
            row = await self._find_order(
                {"orderId": order_id} if order_id else {"orderLinkId": link}
            )
            if row is not None and row.get("orderStatus") in ("Filled", "Cancelled", "Rejected"):
                return row
            if i + 1 < self._fill_polls:
                await self._sleep(0.15)
        return row

    async def _find_order(self, key: dict[str, str]) -> dict[str, Any] | None:
        for path in ("/v5/order/realtime", "/v5/order/history"):
            body = await self._signed("GET", path, params={"category": self._category, **key})
            rows = body.get("result", {}).get("list") or []
            if rows:
                return dict(rows[0])
        return None

    async def order_by_client_id(self, client_id: str) -> Order | None:
        row = await self._find_order({"orderLinkId": client_id})
        return None if row is None else self._order(row)

    async def orders(self) -> Sequence[Order]:
        body = await self._signed(
            "GET", "/v5/order/realtime",
            params={"category": self._category, "settleCoin": "USDT", "openOnly": 0, "limit": 50},
        )  # fmt: skip
        return [
            self._order(r)
            for r in body.get("result", {}).get("list") or []
            if r.get("orderStatus") in _OPEN
        ]

    async def cancel(self, venue_order_id: str) -> Order:
        row = await self._find_order({"orderId": venue_order_id})
        if row is None:
            raise BrokerRejected("unknown_order")
        if row.get("orderStatus") == "Filled":
            raise BrokerRejected("already_filled")
        await self._signed(
            "POST", "/v5/order/cancel",
            body={"category": self._category, "symbol": row["symbol"], "orderId": venue_order_id},
            order_affecting=True,
        )  # fmt: skip
        row = await self._find_order({"orderId": venue_order_id}) or {
            **row,
            "orderStatus": "Cancelled",
        }
        return self._order(row)

    # ---- positions ------------------------------------------------------------------------------
    async def positions(self) -> Sequence[Position]:
        body = await self._signed(
            "GET", "/v5/position/list", params={"category": self._category, "settleCoin": "USDT", "limit": 200}
        )  # fmt: skip
        rows = [r for r in body.get("result", {}).get("list") or [] if _dec(r.get("size")) > 0]
        if not rows:
            return []
        links = await self._opening_links()
        known = await self._known() if self._known is not None else set()
        now = self._clock.now()
        out: list[Position] = []
        for r in rows:
            symbol = str(r["symbol"])
            side = Side.BUY if r.get("side") == "Buy" else Side.SELL
            tags: list[str] = []
            prefix = strategy_prefix_from_client_id(links.get((symbol, side), ""), "bybit")
            if prefix is not None:
                tags.append(f"hnyzon:{prefix}")
            elif symbol in known:
                tags.append(KNOWN_TAG)
            sl, tp = _dec(r.get("stopLoss")), _dec(r.get("takeProfit"))
            out.append(
                Position(
                    id=symbol,
                    instrument=self._canonical(symbol),
                    venue=Venue.BYBIT,
                    side=side,
                    qty=_dec(r.get("size")),
                    entry_price=_dec(r.get("avgPrice")),
                    sl=sl if sl > 0 else None,
                    tp=tp if tp > 0 else None,
                    unrealized_pnl=_dec(r.get("unrealisedPnl")),
                    opened_at=_dt(r.get("createdTime"), now),
                    tags=tuple(tags),
                )
            )
        return out

    async def _opening_links(self) -> dict[tuple[str, Side], str]:
        """Most recent OPENING execution's orderLinkId per (symbol, side)."""
        body = await self._signed(
            "GET", "/v5/execution/list", params={"category": self._category, "execType": "Trade", "limit": 100}
        )  # fmt: skip
        links: dict[tuple[str, Side], str] = {}
        for e in body.get("result", {}).get("list") or []:  # newest first
            if _dec(e.get("closedSize")) > 0:
                continue
            key = (str(e.get("symbol")), Side.BUY if e.get("side") == "Buy" else Side.SELL)
            links.setdefault(key, str(e.get("orderLinkId") or ""))
        return links

    async def _position(self, symbol: str) -> Position:
        for p in await self.positions():
            if p.id == symbol:
                return p
        raise BrokerRejected("unknown_position")

    async def modify_stops(
        self, position_id: str, sl: Decimal | None, tp: Decimal | None
    ) -> Position:
        pos = await self._position(position_id)
        spec = self._spec(pos.instrument)
        payload: dict[str, Any] = {
            "category": self._category, "symbol": position_id, "tpslMode": "Full", "positionIdx": 0,
        }  # fmt: skip
        if sl is not None:
            payload["stopLoss"] = plain(floor_to(sl, spec.tick_size))
        if tp is not None:
            payload["takeProfit"] = plain(floor_to(tp, spec.tick_size))
        try:
            await self._signed(
                "POST", "/v5/position/trading-stop", body=payload, order_affecting=True
            )
        except BrokerRejected as exc:
            if exc.reason != f"venue_{next(iter(_NOT_MODIFIED))}":
                raise
        return await self._position(position_id)

    async def _reduce_only(self, pos: Position, qty: Decimal) -> Order:
        spec = self._spec(pos.instrument)
        self._check_quantity(qty, spec)
        link = f"hz-x{uuid.uuid4().hex[:30]}"
        payload = {
            "category": self._category, "symbol": pos.id,
            "side": "Sell" if pos.side is Side.BUY else "Buy", "orderType": "Market",
            "qty": plain(qty), "reduceOnly": True, "orderLinkId": link, "positionIdx": 0,
        }  # fmt: skip
        body = await self._signed("POST", "/v5/order/create", body=payload, order_affecting=True)
        order_id = str(body.get("result", {}).get("orderId", ""))
        row = await self._await_fill(order_id, link) or {
            "orderId": order_id, "orderLinkId": link, "symbol": pos.id, "side": payload["side"],
            "qty": plain(qty), "orderStatus": "New", "reduceOnly": True,
        }  # fmt: skip
        return self._order({**row, "reduceOnly": True})

    async def reduce_position(self, position_id: str, qty: Decimal) -> Order:
        pos = await self._position(position_id)
        if qty <= 0 or qty >= pos.qty:
            raise BrokerRejected("invalid_quantity")
        return await self._reduce_only(pos, qty)

    async def close_position(self, position_id: str) -> Order:
        pos = await self._position(position_id)
        return await self._reduce_only(pos, pos.qty)

    async def close_tagged(self, tag: str) -> Sequence[CloseResult]:
        results: list[CloseResult] = []
        for pos in await self.positions():
            wanted = tag in pos.tags or (tag == "*" and any(is_system_tag(t) for t in pos.tags))
            if not wanted:
                continue
            try:
                await self._reduce_only(pos, pos.qty)
                results.append(CloseResult(position_id=pos.id, closed=True))
            except Exception as exc:  # report per position, never abort the sweep
                results.append(
                    CloseResult(position_id=pos.id, closed=False, error=type(exc).__name__)
                )
        return results

    # ---- history (outcome sync) -----------------------------------------------------------------
    async def close_info(
        self, venue_position_id: str, since: datetime | None = None
    ) -> CloseInfo | None:
        params: dict[str, Any] = {
            "category": self._category,
            "symbol": venue_position_id,
            "limit": 50,
        }
        if since is not None:
            params["startTime"] = int(since.timestamp() * 1000)
        body = await self._signed("GET", "/v5/position/closed-pnl", params=params)
        rows = body.get("result", {}).get("list") or []
        if not rows:
            return None
        fees = sum((_dec(r.get("openFee")) + _dec(r.get("closeFee")) for r in rows), ZERO)
        net = sum((_dec(r.get("closedPnl")) for r in rows), ZERO)  # Bybit's closedPnl is after fees
        last = rows[0]
        liquidated = any(r.get("execType") == "BustTrade" for r in rows)
        return CloseInfo(
            price=_dec(last.get("avgExitPrice")), pnl=net + fees, fees=fees,
            reason="liquidation" if liquidated else "closed",
            closed_at=_dt(last.get("updatedTime"), self._clock.now()),
        )  # fmt: skip
