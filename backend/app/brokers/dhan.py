"""DhanHQ v2 broker adapter (NSE equity and index futures).

API shapes come from the official docs (dhanhq.co/docs/v2: orders, super-order, portfolio, funds) read on
2026-10-24 - DOC-DERIVED, NOT live-verified (needs the user's credentials; ``scripts/live_smoke_dhan.py``).

Design:

* Entries are SUPER ORDERS (market entry + attached target and stop-loss legs), so the exit protection lives at
  the exchange side from the first millisecond. ``correlationId`` carries the client id (``hz<strategy8><hash>``,
  25 chars); Dhan does NOT enforce its uniqueness, so ``place_order`` looks the id up first (a read) and adopts an
  existing order instead of ever placing a duplicate.
* Product types: Dhan calls MIS ``INTRADAY`` and NRML ``MARGIN``. The default is ``INTRADAY`` so the broker's own
  auto square-off is a backstop for every day trade; a tag ``product:CNC`` on the intent overrides it for
  swing/positional strategies. The profile square-off planner (app.execution.squareoff) exits MIS positions
  15 minutes before the close.
* Positions have no id or tag: id = ``<segment>:<securityId>:<product>``; the strategy is read from the
  ``correlationId`` of the order that opened them. A fallback ``known_positions`` hook keeps system positions
  attributed after Dhan drops the order history (CNC held overnight).
* Quantity: our ``qty`` for index futures is LOTS; Dhan wants units (qty x lot size).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.brokers.base import (
    KNOWN_TAG,
    NIL,
    Credentials,
    KnownPositions,
    classify_transport,
    mask_account,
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
from app.core.interfaces import Clock
from app.core.logging import get_logger
from app.core.models import AccountState, InstrumentSpec, Order, OrderIntent, Position
from app.core.models.ops import CloseResult, HealthStatus, Tick
from app.core.tags import is_system_tag, strategy_prefix_from_client_id, venue_client_id
from app.data.http import make_client
from app.data.providers.dhan import DhanInstrument, DhanProvider

log = get_logger(__name__)
IST = ZoneInfo("Asia/Kolkata")
D = Decimal
ZERO = D(0)

LIVE_URL = "https://api.dhan.co/v2"
SANDBOX_URL = "https://sandbox.dhan.co/v2"
ENVIRONMENT_OF_URL = {LIVE_URL: Environment.LIVE, SANDBOX_URL: Environment.DEMO}
PRODUCTS = {
    "MIS": "INTRADAY",
    "INTRADAY": "INTRADAY",
    "CNC": "CNC",
    "NRML": "MARGIN",
    "MARGIN": "MARGIN",
}
_STATE = {
    "TRANSIT": OrderState.ACKED,
    "PENDING": OrderState.ACKED,
    "PART_TRADED": OrderState.PARTIAL,
    "TRADED": OrderState.FILLED,
    "CLOSED": OrderState.FILLED,  # super order: entry filled and an exit leg completed
    "REJECTED": OrderState.REJECTED,
    "CANCELLED": OrderState.CANCELLED,
    "EXPIRED": OrderState.CANCELLED,
}
_WORKING = ("TRANSIT", "PENDING", "PART_TRADED")
Sleep = Callable[[float], Awaitable[None]]


def _dec(value: Any) -> Decimal:
    try:
        return D(str(value)) if value not in (None, "") else ZERO
    except Exception:
        return ZERO


def _time(raw: Any, fallback: datetime) -> datetime:
    """Dhan timestamps are naive IST strings (``2026-01-05 14:30:00``)."""
    if not raw:
        return fallback
    try:
        parsed = datetime.fromisoformat(str(raw).replace(" ", "T"))
    except ValueError:
        return fallback
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=IST)).astimezone(UTC)


def position_id(segment: str, security_id: str, product: str) -> str:
    return f"{segment}:{security_id}:{product}"


def split_position_id(pid: str) -> tuple[str, str, str]:
    parts = pid.split(":")
    if len(parts) != 3:
        raise BrokerRejected("unknown_position")
    return parts[0], parts[1], parts[2]


class DhanBroker:
    venue = "dhan"

    def __init__(
        self,
        clock: Clock,
        credentials: Credentials,
        provider: DhanProvider,
        *,
        environment: Environment,
        base_url: str = LIVE_URL,
        tenant_id: uuid.UUID = NIL,
        transport: httpx.AsyncBaseTransport | None = None,
        known_positions: KnownPositions | None = None,
        default_product: str = "MIS",
        fill_polls: int = 3,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        derived = ENVIRONMENT_OF_URL.get(base_url.rstrip("/"))
        if derived is None or derived is not environment:
            raise EnvironmentMismatchError(
                f"base url {base_url!r} does not belong to environment {environment.value}",
                missing_input="dhan_environment",
            )
        if default_product.upper() not in PRODUCTS:
            raise ValueError(f"unknown Dhan product {default_product!r}")
        self._clock, self._creds, self.environment = clock, credentials, environment
        self._provider, self._tenant = provider, tenant_id
        self._client = make_client(base_url=base_url.rstrip("/"), transport=transport)
        self._known, self._fill_polls, self._sleep = known_positions, fill_polls, sleep
        self._product = PRODUCTS[default_product.upper()]
        self._client_id: str | None = None
        self._reverse_map: dict[tuple[str, str], str] | None = None

    def __repr__(self) -> str:
        return f"DhanBroker(environment={self.environment.value})"

    async def aclose(self) -> None:
        await self._client.aclose()

    # ---- transport ------------------------------------------------------------------------------
    async def _call(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        order_affecting: bool = False,
        ok_missing: bool = False,
    ) -> Any:
        creds = await self._creds.get()
        token, client_id = creds.get("access_token", ""), creds.get("client_id", "")
        if not token or not client_id:
            raise BrokerAuthError("dhan credentials are not configured")
        self._client_id = client_id
        headers = {
            "access-token": token,
            "client-id": client_id,
            "Content-Type": "application/json",
        }
        payload = dict(body) if body is not None else None
        if payload is not None and "dhanClientId" not in payload:
            payload["dhanClientId"] = client_id
        attempts = 3 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                response = await self._client.request(method, path, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                if attempt + 1 < attempts:
                    await self._sleep(0.2 * (attempt + 1))
                    continue
                raise classify_transport(exc, order_affecting=order_affecting) from None
            if response.status_code >= 500 and method == "GET" and attempt + 1 < attempts:
                await self._sleep(0.2 * (attempt + 1))
                continue
            return self._parse(response, order_affecting=order_affecting, ok_missing=ok_missing)
        raise BrokerUnavailable("the broker did not answer")  # pragma: no cover

    def _parse(self, response: httpx.Response, *, order_affecting: bool, ok_missing: bool) -> Any:
        status = response.status_code
        if status == 404 and ok_missing:
            return None
        if status in (401, 403):
            raise BrokerAuthError(
                "dhan refused the access token or the source IP (static IP whitelisting)"
            )
        if status == 429:
            raise BrokerRateLimited("dhan rate limit hit", retry_after=1.0)
        if status >= 500:
            if order_affecting:
                raise UnknownOutcome(f"dhan answered HTTP {status}; outcome unknown")
            raise BrokerUnavailable(f"dhan answered HTTP {status}")
        try:
            data = response.json()
        except ValueError:
            if status < 300 and order_affecting:
                raise UnknownOutcome("dhan sent an unreadable answer; outcome unknown") from None
            if status < 300:
                raise BrokerUnavailable("dhan sent an unreadable answer") from None
            data = {}
        if status >= 400:
            self._raise_for_error(data if isinstance(data, dict) else {})
        return data

    @staticmethod
    def _raise_for_error(data: dict[str, Any]) -> None:
        code = str(data.get("errorCode") or "")
        msg = str(data.get("errorMessage") or data.get("omsErrorDescription") or "")
        low = msg.lower()
        if code in ("DH-901", "DH-902", "DH-903") or "token" in low:
            raise BrokerAuthError("dhan rejected the credentials or permissions")
        if code == "DH-904":
            raise BrokerRateLimited("dhan rate limit hit", retry_after=1.0)
        if "margin" in low or "insufficient" in low or "funds" in low:
            raise BrokerRejected("insufficient_margin")
        if "quantity" in low or "lot" in low:
            raise BrokerRejected("invalid_quantity")
        if "stop" in low or "trigger" in low or "target" in low:
            raise BrokerRejected("invalid_stops")
        if "market" in low and "closed" in low:
            raise BrokerRejected("market_closed")
        raise BrokerRejected(f"venue_{code or 'error'}", "Dhan refused the request.")

    # ---- instruments / market data --------------------------------------------------------------
    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        return await self._provider.instrument_spec(symbol)

    async def _resolve(self, symbol: str) -> tuple[str, DhanInstrument, InstrumentSpec]:
        canonical, inst, spec = await self._provider.resolve_instrument(symbol)
        spec = await self._provider.instrument_spec(canonical)
        return canonical, inst, spec

    async def _reverse(self) -> dict[tuple[str, str], str]:
        if self._reverse_map is None:
            mapping: dict[tuple[str, str], str] = {}
            master = self._provider._master
            for canonical in master.canonical_symbols():
                if Venue.DHAN not in master.venues_for(canonical):
                    continue
                try:
                    _, inst, _ = await self._provider.resolve_instrument(canonical)
                except Exception:
                    log.info(
                        "dhan_instrument_unresolved", instrument=canonical
                    )  # e.g. an expired contract
                    continue  # positions in it fall back to the raw symbol
                mapping[(inst.exchange_segment, inst.security_id)] = canonical
            self._reverse_map = mapping
        return self._reverse_map

    async def quote(self, symbol: str) -> Tick:
        canonical, inst, _ = await self._resolve(symbol)
        data = await self._call(
            "POST", "/marketfeed/quote", body={inst.exchange_segment: [int(inst.security_id)]}
        )
        try:
            q = data["data"][inst.exchange_segment][inst.security_id]
            bid = _dec(q["depth"]["buy"][0]["price"])
            ask = _dec(q["depth"]["sell"][0]["price"])
        except (KeyError, IndexError, TypeError):
            raise BrokerUnavailable(f"dhan returned no usable book for {symbol}") from None
        if bid <= 0 or ask <= 0 or bid > ask:
            raise BrokerUnavailable(f"dhan returned an empty or crossed book for {symbol}")
        stamp = self._clock.now()
        raw = str(q.get("last_trade_time", ""))
        try:
            parsed = datetime.strptime(raw, "%d/%m/%Y %H:%M:%S").replace(tzinfo=IST)
            stamp = parsed.astimezone(UTC) if parsed.year >= 2000 else stamp
        except ValueError:
            pass
        return Tick(instrument=canonical, bid=bid, ask=ask, time=stamp)

    # ---- account --------------------------------------------------------------------------------
    async def _funds(self) -> dict[str, Any]:
        data = await self._call("GET", "/fundlimit")
        if not isinstance(data, dict):
            raise BrokerUnavailable("dhan sent an unexpected funds answer")
        if data.get("dhanClientId"):
            self._client_id = str(data["dhanClientId"])
        return data

    async def verify_credentials(self) -> str:
        """Link-time check: the token works and names an account. Dhan tokens cannot withdraw (no payout API)."""
        await self._funds()
        return mask_account("dhan", self._client_id or "")

    async def account(self) -> AccountState:
        funds = await self._funds()
        positions = await self._call("GET", "/positions") or []
        realized = sum((_dec(p.get("realizedProfit")) for p in positions), ZERO)
        floating = sum((_dec(p.get("unrealizedProfit")) for p in positions), ZERO)
        start = _dec(funds.get("sodLimit"))
        balance = start + realized
        return AccountState(
            account_ref=mask_account("dhan", self._client_id or ""), venue=Venue.DHAN, environment=self.environment,
            currency="INR", equity=balance + floating, balance=balance, day_start_balance=start,
            realized_pnl_today=realized, floating_pnl=floating, free_margin=_dec(funds.get("availabelBalance")),
            as_of=self._clock.now(),
        )  # fmt: skip

    async def healthcheck(self) -> HealthStatus:
        now = self._clock.now()
        try:
            await self._funds()
        except Exception as exc:
            return HealthStatus(ok=False, detail=type(exc).__name__, checked_at=now)
        return HealthStatus(ok=True, detail=f"dhan {self.environment.value}", checked_at=now)

    # ---- orders ---------------------------------------------------------------------------------
    def _product_for(self, intent: OrderIntent, spec: InstrumentSpec) -> str:
        product = self._product
        for tag in intent.tags:
            if tag.startswith("product:"):
                requested = tag.removeprefix("product:").upper()
                if requested not in PRODUCTS:
                    raise BrokerRejected("unsupported", f"unknown Dhan product {requested!r}")
                product = PRODUCTS[requested]
        allowed = {PRODUCTS[p] for p in spec.product_types if p in PRODUCTS}
        if allowed and product not in allowed:
            raise BrokerRejected(
                "unsupported", f"{spec.canonical} cannot be traded as {product} on Dhan"
            )
        return product

    def _order(
        self,
        row: dict[str, Any],
        canonical: str,
        multiplier: Decimal,
        *,
        intent: OrderIntent | None = None,
    ) -> Order:
        now = self._clock.now()
        cid = str(row.get("correlationId") or "")
        state = _STATE.get(str(row.get("orderStatus")), OrderState.ACKED)
        units = _dec(row.get("quantity"))
        filled_units = _dec(row.get("filledQty"))
        qty = (units / multiplier) if units > 0 else D("0.00000001")
        filled = min(filled_units / multiplier, qty)
        avg = _dec(row.get("averageTradedPrice"))
        segment, security = str(row.get("exchangeSegment")), str(row.get("securityId"))
        product = str(row.get("productType"))
        return Order(
            id=intent.id if intent else stable_uuid("dhan", cid or row.get("orderId")),
            tenant_id=intent.tenant_id if intent else self._tenant,
            intent_id=intent.id if intent else stable_uuid("dhan-intent", cid or row.get("orderId")),
            venue_order_id=str(row.get("orderId")), instrument=canonical,
            side=Side.BUY if row.get("transactionType") == "BUY" else Side.SELL, qty=qty, filled_qty=filled,
            state=state, reject_reason=str(row.get("omsErrorDescription") or "rejected") if state is OrderState.REJECTED else None,
            client_order_id=cid or None, avg_fill_price=avg if filled > 0 and avg > 0 else None,
            position_id=position_id(segment, security, product) if filled > 0 else None,
            created_at=_time(row.get("createTime"), now), updated_at=_time(row.get("updateTime"), now),
        )  # fmt: skip

    async def place_order(self, intent: OrderIntent) -> Order:
        if intent.environment is not self.environment:
            raise BrokerRejected("environment_mismatch")
        canonical, inst, spec = await self._resolve(intent.instrument)
        product = self._product_for(intent, spec)
        multiplier = spec.contract_multiplier if inst.instrument.startswith("FUT") else D(1)
        if (
            intent.qty < spec.min_qty
            or intent.qty > spec.max_qty
            or intent.qty != intent.qty.to_integral_value()
        ):
            raise BrokerRejected("invalid_quantity")
        if intent.tp is None:  # Dhan requires both legs
            raise BrokerRejected(
                "invalid_stops", "Dhan super orders need both a stop-loss and a target"
            )
        cid = venue_client_id(intent.idempotency_key, "dhan", intent.strategy_id)
        existing = await self.order_by_client_id(
            cid
        )  # Dhan does not enforce unique correlation ids
        if existing is not None:
            return existing
        tick = await self.quote(intent.instrument)
        price = tick.ask if intent.side is Side.BUY else tick.bid
        if (
            intent.side is Side.BUY
            and (intent.sl >= price or (intent.tp is not None and intent.tp <= price))
        ) or (
            intent.side is Side.SELL
            and (intent.sl <= price or (intent.tp is not None and intent.tp >= price))
        ):
            raise BrokerRejected("invalid_stops")
        body: dict[str, Any] = {
            "correlationId": cid, "transactionType": intent.side.value.upper(),
            "exchangeSegment": inst.exchange_segment, "productType": product, "orderType": "MARKET",
            "securityId": inst.security_id, "quantity": int(intent.qty * multiplier), "price": 0,
            "stopLossPrice": float(intent.sl), "targetPrice": float(intent.tp),
            "trailingJump": 0,
        }  # fmt: skip
        data = await self._call("POST", "/super/orders", body=body, order_affecting=True)
        order_id = str((data or {}).get("orderId", ""))
        row = await self._await_entry(order_id, cid)
        row = row or {
            **body,
            "orderId": order_id,
            "orderStatus": (data or {}).get("orderStatus", "PENDING"),
            "filledQty": 0,
        }
        return self._order(row, canonical, multiplier, intent=intent)

    async def _await_entry(self, order_id: str, cid: str) -> dict[str, Any] | None:
        row: dict[str, Any] | None = None
        for i in range(self._fill_polls):
            row = await self._find(cid)
            if row is not None and str(row.get("orderStatus")) not in _WORKING:
                return row
            if i + 1 < self._fill_polls:
                await self._sleep(0.15)
        return row

    async def _super_orders(self) -> list[dict[str, Any]]:
        data = await self._call("GET", "/super/orders")
        return [r for r in (data or []) if isinstance(r, dict)]

    async def _find(self, cid: str) -> dict[str, Any] | None:
        for row in await self._super_orders():
            if row.get("correlationId") == cid:
                return row
        data = await self._call("GET", f"/orders/external/{cid}", ok_missing=True)
        return data if isinstance(data, dict) and data.get("orderId") else None

    async def _canonical_and_multiplier(self, row: dict[str, Any]) -> tuple[str, Decimal]:
        key = (str(row.get("exchangeSegment")), str(row.get("securityId")))
        canonical = (await self._reverse()).get(key) or str(row.get("tradingSymbol") or key[1])
        mult = D(1)
        if canonical in self._provider._master.canonical_symbols():
            try:
                _, inst, spec = await self._resolve(canonical)
                mult = spec.contract_multiplier if inst.instrument.startswith("FUT") else D(1)
            except Exception:
                mult = D(1)
        return canonical, mult

    async def order_by_client_id(self, client_id: str) -> Order | None:
        row = await self._find(client_id)
        if row is None:
            return None
        canonical, mult = await self._canonical_and_multiplier(row)
        return self._order(row, canonical, mult)

    async def orders(self) -> Sequence[Order]:
        out: list[Order] = []
        for row in await self._super_orders():
            if str(row.get("orderStatus")) in _WORKING:
                canonical, mult = await self._canonical_and_multiplier(row)
                out.append(self._order(row, canonical, mult))
        return out

    async def cancel(self, venue_order_id: str) -> Order:
        rows = [r for r in await self._super_orders() if str(r.get("orderId")) == venue_order_id]
        if not rows:
            raise BrokerRejected("unknown_order")
        row = rows[0]
        if str(row.get("orderStatus")) in ("TRADED", "CLOSED"):
            raise BrokerRejected("already_filled")
        await self._call(
            "DELETE", f"/super/orders/{venue_order_id}/ENTRY_LEG", order_affecting=True
        )
        canonical, mult = await self._canonical_and_multiplier(row)
        return self._order({**row, "orderStatus": "CANCELLED"}, canonical, mult)

    # ---- positions ------------------------------------------------------------------------------
    async def positions(self) -> Sequence[Position]:
        raw = await self._call("GET", "/positions") or []
        live = [
            p
            for p in raw
            if isinstance(p, dict)
            and _dec(p.get("netQty")) != 0
            and p.get("positionType") != "CLOSED"
        ]
        if not live:
            return []
        supers = await self._super_orders()
        known = await self._known() if self._known is not None else set()
        now = self._clock.now()
        out: list[Position] = []
        for p in live:
            segment, security, product = (
                str(p["exchangeSegment"]),
                str(p["securityId"]),
                str(p["productType"]),
            )
            pid = position_id(segment, security, product)
            side = Side.BUY if _dec(p.get("netQty")) > 0 else Side.SELL
            canonical, mult = await self._canonical_and_multiplier(p)
            opener = self._opening_super_order(supers, segment, security, product, side)
            tags: list[str] = []
            sl = tp = None
            opened = now
            if opener is not None:
                prefix = strategy_prefix_from_client_id(
                    str(opener.get("correlationId") or ""), "dhan"
                )
                if prefix is not None:
                    tags.append(f"hnyzon:{prefix}")
                sl, tp = self._legs(opener)
                opened = _time(opener.get("createTime"), now)
            if not tags and pid in known:
                tags.append(KNOWN_TAG)
            avg = _dec(p.get("buyAvg") if side is Side.BUY else p.get("sellAvg"))
            out.append(
                Position(
                    id=pid,
                    instrument=canonical,
                    venue=Venue.DHAN,
                    side=side,
                    qty=abs(_dec(p.get("netQty"))) / mult,
                    entry_price=avg if avg > 0 else _dec(p.get("costPrice")),
                    sl=sl,
                    tp=tp,
                    unrealized_pnl=_dec(p.get("unrealizedProfit")),
                    opened_at=opened,
                    tags=tuple(tags),
                )
            )
        return out

    @staticmethod
    def _opening_super_order(
        supers: list[dict[str, Any]], segment: str, security: str, product: str, side: Side
    ) -> dict[str, Any] | None:
        wanted = "BUY" if side is Side.BUY else "SELL"
        matches = [
            r for r in supers
            if str(r.get("exchangeSegment")) == segment and str(r.get("securityId")) == security
            and str(r.get("productType")) == product and r.get("transactionType") == wanted
            and str(r.get("orderStatus")) in ("TRADED", "PART_TRADED", "CLOSED")
        ]  # fmt: skip
        return max(matches, key=lambda r: str(r.get("createTime") or ""), default=None)

    @staticmethod
    def _legs(row: dict[str, Any]) -> tuple[Decimal | None, Decimal | None]:
        sl = tp = None
        for leg in row.get("legDetails") or []:
            if str(leg.get("orderStatus")) in ("CANCELLED", "REJECTED"):
                continue
            price = _dec(leg.get("price"))
            if price <= 0:
                continue
            if leg.get("legName") == "STOP_LOSS_LEG":
                sl = price
            elif leg.get("legName") == "TARGET_LEG":
                tp = price
        return sl, tp

    async def _position(self, pid: str) -> Position:
        split_position_id(pid)  # raises BrokerRejected("unknown_position") on a malformed id
        for p in await self.positions():
            if p.id == pid:
                return p
        raise BrokerRejected("unknown_position")

    async def _opener_for(self, pos: Position) -> dict[str, Any] | None:
        segment, security, product = split_position_id(pos.id)
        return self._opening_super_order(
            await self._super_orders(), segment, security, product, pos.side
        )

    async def modify_stops(
        self, position_id_: str, sl: Decimal | None, tp: Decimal | None
    ) -> Position:
        pos = await self._position(position_id_)
        opener = await self._opener_for(pos)
        if opener is None:
            raise BrokerRejected(
                "unsupported", "this position has no super order whose legs can be modified"
            )
        order_id = str(opener["orderId"])
        if sl is not None:
            await self._call(
                "PUT", f"/super/orders/{order_id}",
                body={"orderId": order_id, "legName": "STOP_LOSS_LEG", "stopLossPrice": float(sl), "trailingJump": 0},
                order_affecting=True,
            )  # fmt: skip
        if tp is not None:
            await self._call(
                "PUT", f"/super/orders/{order_id}",
                body={"orderId": order_id, "legName": "TARGET_LEG", "targetPrice": float(tp)}, order_affecting=True,
            )  # fmt: skip
        return await self._position(position_id_)

    async def _exit(self, pos: Position, qty: Decimal, *, full: bool) -> Order:
        segment, security, product = split_position_id(pos.id)
        canonical, mult = pos.instrument, D(1)
        if canonical in self._provider._master.canonical_symbols():
            _, inst, spec = await self._resolve(canonical)
            mult = spec.contract_multiplier if inst.instrument.startswith("FUT") else D(1)
        if full:
            opener = await self._opener_for(pos)
            if (
                opener is not None
            ):  # drop the protective legs first so they cannot fire into a flat book
                await self._call(
                    "DELETE", f"/super/orders/{opener['orderId']}/ENTRY_LEG", order_affecting=True
                )
        cid = f"hzx-{uuid.uuid4().hex[:20]}"
        body = {
            "correlationId": cid, "transactionType": "SELL" if pos.side is Side.BUY else "BUY",
            "exchangeSegment": segment, "productType": product, "orderType": "MARKET", "validity": "DAY",
            "securityId": security, "quantity": int(qty * mult), "price": 0,
        }  # fmt: skip
        data = await self._call("POST", "/orders", body=body, order_affecting=True)
        row = {**body, "orderId": (data or {}).get("orderId", ""), "orderStatus": "TRADED", "filledQty": body["quantity"],
               "averageTradedPrice": 0, "tradingSymbol": canonical}  # fmt: skip
        found = await self._find(cid)
        return self._order(found or row, canonical, mult)

    async def reduce_position(self, position_id_: str, qty: Decimal) -> Order:
        pos = await self._position(position_id_)
        if qty <= 0 or qty >= pos.qty or qty != qty.to_integral_value():
            raise BrokerRejected("invalid_quantity")
        return await self._exit(pos, qty, full=False)

    async def close_position(self, position_id_: str) -> Order:
        pos = await self._position(position_id_)
        return await self._exit(pos, pos.qty, full=True)

    async def close_tagged(self, tag: str) -> Sequence[CloseResult]:
        results: list[CloseResult] = []
        for pos in await self.positions():
            if not (tag in pos.tags or (tag == "*" and any(is_system_tag(t) for t in pos.tags))):
                continue
            try:
                await self._exit(pos, pos.qty, full=True)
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
        segment, security, product = split_position_id(venue_position_id)
        data = await self._call("GET", "/trades") or []
        trades = [
            t for t in data
            if isinstance(t, dict) and str(t.get("exchangeSegment")) == segment
            and str(t.get("securityId")) == security and str(t.get("productType")) == product
            and (since is None or _time(t.get("createTime"), since) >= since)
        ]  # fmt: skip
        if not trades:
            return None
        buys = [t for t in trades if t.get("transactionType") == "BUY"]
        sells = [t for t in trades if t.get("transactionType") == "SELL"]
        bq, sq = (
            sum((_dec(t["tradedQuantity"]) for t in buys), ZERO),
            sum((_dec(t["tradedQuantity"]) for t in sells), ZERO),
        )
        if bq == 0 or sq == 0 or bq != sq:
            return None  # not (yet) a completed round trip

        def value(ts: list[dict[str, Any]]) -> Decimal:
            return sum((_dec(t["tradedQuantity"]) * _dec(t["tradedPrice"]) for t in ts), ZERO)

        fee_keys = (
            "brokerageCharges",
            "serviceTax",
            "stt",
            "sebiTax",
            "exchangeTransactionCharges",
            "stampDuty",
        )
        fees = sum((_dec(t.get(k)) for t in trades for k in fee_keys), ZERO)
        last = max(enumerate(trades), key=lambda it: (str(it[1].get("createTime") or ""), it[0]))[
            1
        ]  # ties: later row
        return CloseInfo(
            price=_dec(last.get("tradedPrice")), pnl=value(sells) - value(buys), fees=fees, reason="closed",
            closed_at=_time(last.get("createTime"), self._clock.now()),
        )  # fmt: skip
