"""MetaTrader 5 broker adapter (Windows terminal, official ``MetaTrader5`` package; imported lazily).

Facts used (docs.mql5.com/python_metatrader5): ``order_send`` with ``TRADE_ACTION_DEAL`` / ``TRADE_ACTION_SLTP``;
a result ``retcode`` of ``TRADE_RETCODE_DONE`` (10009) means done, 10008 placed; positions are tagged by the
``magic`` number (derived from the strategy id, ``app.core.tags.mt5_magic``) and the client order id travels in
``comment`` (<= 31 chars). The terminal API is NOT thread-safe: every call runs on a worker thread under one lock.

Safety:

* the terminal is the venue, so "never reached" = the terminal reports it is disconnected (``BrokerUnavailable``);
  any other missing answer after ``order_send`` is ``UnknownOutcome`` and is resolved by comment lookup;
* the comment is not unique at the venue, so ``place_order`` looks it up first and adopts an existing order;
* the account type (demo / real) is read from the terminal and must match the declared environment;
* with ``credentials`` (login / password / server from the vault) the adapter logs the local terminal in itself before a
  call and again if something switched the terminal to another account; without them it attaches to a terminal that is
  already logged in. Secrets are read from the vault only when a login is needed and never reach messages or ``repr``.

NOT live-verified in this repository (needs a terminal on Windows); ``tests/venues/mt5_venue.py`` is a faithful fake
of the API surface used here.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import ModuleType
from typing import Any, TypeVar

from app.brokers.base import NIL, Credentials, mask_account, stable_uuid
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
from app.core.tags import (
    is_mt5_system_magic,
    is_system_tag,
    mt5_magic,
    mt5_position_tag,
    venue_client_id,
)
from app.data.providers.mt5 import import_mt5

log = get_logger(__name__)
D = Decimal
ZERO = D(0)
T = TypeVar("T")
_SUFFIXES = ("", ".m", "m", ".pro", ".r", ".raw", "#", ".ecn", ".std", ".c", "_i")
CLOSE_COMMENT = "hz-close"

# retcode -> BrokerRejected reason (the venue said no, definitively)
_REJECT = {
    10014: "invalid_quantity",
    10015: "invalid_stops",
    10016: "invalid_stops",
    10017: "trading_disabled",
    10018: "market_closed",
    10019: "insufficient_margin",
    10020: "price_moved",
    10006: "venue_rejected",
    10004: "price_moved",  # requote
    10030: "unsupported",  # unsupported filling mode
    10013: "unsupported",  # invalid request
    10027: "trading_disabled",  # autotrading disabled by the client terminal
    10031: "",  # handled separately
}
_AMBIGUOUS = {10012, 10021, 10031, 10032}  # request timeout, no quotes, no connection, ...
_DONE = 10009
_PLACED = 10008
_PARTIAL = 10010


def _d(value: Any) -> Decimal:
    return D(str(value))


class Mt5Broker:
    venue = "mt5"

    def __init__(
        self,
        clock: Clock,
        *,
        environment: Environment,
        mt5_module: ModuleType | Any | None = None,
        master: InstrumentMaster | None = None,
        server_offset: timedelta = timedelta(0),
        tenant_id: uuid.UUID = NIL,
        deviation: int = 20,
        credentials: Credentials | None = None,
        terminal_path: str | None = None,
        connect_timeout_ms: int = 30_000,
    ) -> None:
        module = mt5_module if mt5_module is not None else import_mt5()
        if module is None:
            raise BrokerUnavailable(
                "MetaTrader5 SDK not available (Windows only: pip install metatrader5)"
            )
        self._mt5: Any = module
        self._clock, self.environment = clock, environment
        self._master = master or InstrumentMaster.from_yaml()
        self._offset, self._tenant, self._deviation = server_offset, tenant_id, deviation
        self._lock = asyncio.Lock()
        self._symbols: dict[str, str] = {}
        self._credentials, self._terminal_path = credentials, terminal_path or None
        self._timeout_ms = connect_timeout_ms
        self._login: int | None = None  # the (non-secret) account number once known

    def __repr__(self) -> str:
        return f"Mt5Broker(environment={self.environment.value})"

    # ---- plumbing -------------------------------------------------------------------------------
    async def _run(self, fn: Callable[[], T]) -> T:
        async with self._lock:
            if self._credentials is not None:
                await self._ensure_session(self._credentials)
            return await asyncio.to_thread(fn)

    async def _ensure_session(self, credentials: Credentials) -> None:
        if self._login is not None and await asyncio.to_thread(self._on_account, self._login):
            return
        values = await credentials.get()
        try:
            login = int(values["login"].strip())
        except (KeyError, ValueError):
            raise BrokerAuthError("the MT5 login must be the numeric account number") from None
        password, server = values.get("password", ""), values.get("server", "")
        await asyncio.to_thread(self._attach, login, password, server)
        self._login = login

    def _on_account(self, login: int) -> bool:
        info = self._mt5.account_info()
        return bool(info is not None and int(info.login) == login and self._connected())

    def _attach(self, login: int, password: str, server: str) -> None:
        """Log the terminal in (worker thread, under the lock). Failures never include the password."""
        if self._mt5.account_info() is None:
            kwargs: dict[str, Any] = {
                "login": login,
                "password": password,
                "server": server,
                "timeout": self._timeout_ms,
            }
            if self._terminal_path:
                kwargs["path"] = self._terminal_path
            ok = self._mt5.initialize(**kwargs)
        else:
            ok = self._mt5.login(login, password=password, server=server, timeout=self._timeout_ms)
        if ok:
            return
        code, text = self._last_error()
        if code == -6:
            raise BrokerAuthError(
                "MT5 rejected the login: check the account number, password and server name"
            )
        if code in (-10003, -10004, -10005):
            raise BrokerUnavailable(
                f"the MetaTrader 5 terminal could not be started ({code}): install MetaTrader 5 on this PC "
                "or set HNYZON_MT5_TERMINAL_PATH to its terminal64.exe"
            )
        raise BrokerUnavailable(f"the MetaTrader 5 terminal did not connect ({code}: {text})")

    def _last_error(self) -> tuple[int, str]:
        try:
            code, text = self._mt5.last_error()
            return int(code), str(text)
        except Exception:
            return 0, "unknown"

    def _server_time(self, seconds: Any) -> datetime:
        return datetime.fromtimestamp(int(seconds), tz=UTC) - self._offset

    def _connected(self) -> bool:
        info = self._mt5.terminal_info()
        return bool(info is not None and getattr(info, "connected", False))

    async def _symbol(self, canonical: str) -> str:
        cached = self._symbols.get(canonical)
        if cached is not None:
            return cached
        base = self._master.resolve(canonical, Venue.MT5).venue_symbol
        for suffix in _SUFFIXES:
            name = base + suffix
            info = await self._run(lambda n=name: self._mt5.symbol_info(n))  # type: ignore[misc]
            if info is not None:
                await self._run(lambda n=name: self._mt5.symbol_select(n, True))  # type: ignore[misc]
                self._symbols[canonical] = name
                return name
        raise BrokerRejected("trading_disabled", f"{base} is not available in this MT5 terminal")

    def _canonical(self, venue_symbol: str) -> str:
        for suffix in sorted(_SUFFIXES, key=len, reverse=True):
            if suffix and venue_symbol.endswith(suffix):
                try:
                    return self._master.to_canonical(Venue.MT5, venue_symbol[: -len(suffix)])
                except Exception:
                    break
        try:
            return self._master.to_canonical(Venue.MT5, venue_symbol)
        except Exception:
            return venue_symbol

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        canonical = self._master.normalize(symbol)
        spec = self._master.resolve(canonical, Venue.MT5)
        name = await self._symbol(canonical)
        info = await self._run(lambda: self._mt5.symbol_info(name))
        if info is None:
            raise BrokerUnavailable(f"no symbol info for {name}")
        return spec.model_copy(
            update={
                "venue_symbol": name,
                "tick_size": _d(info.trade_tick_size), "tick_value": _d(info.trade_tick_value),
                "lot_step": _d(info.volume_step), "min_qty": _d(info.volume_min), "max_qty": _d(info.volume_max),
                "contract_multiplier": _d(info.trade_contract_size),
            }
        )  # fmt: skip

    async def quote(self, symbol: str) -> Tick:
        canonical = self._master.normalize(symbol)
        name = await self._symbol(canonical)
        tick = await self._run(lambda: self._mt5.symbol_info_tick(name))
        if tick is None or _d(tick.bid) <= 0 or _d(tick.ask) <= 0 or _d(tick.bid) > _d(tick.ask):
            raise BrokerUnavailable(f"MT5 has no usable quote for {name}")
        return Tick(
            instrument=canonical,
            bid=_d(tick.bid),
            ask=_d(tick.ask),
            time=self._server_time(tick.time),
        )

    # ---- account --------------------------------------------------------------------------------
    def _account_environment(self, info: Any) -> Environment:
        return (
            Environment.LIVE
            if info.trade_mode == self._mt5.ACCOUNT_TRADE_MODE_REAL
            else Environment.DEMO
        )

    async def verify_credentials(self) -> str:
        """Link-time check: terminal connected, account type matches the declared environment."""
        info = await self._run(lambda: self._mt5.account_info())
        if info is None:
            raise BrokerAuthError("the MT5 terminal is not logged in to an account")
        if getattr(info, "trade_allowed", True) is False:
            raise BrokerAuthError(
                "this MT5 login cannot trade (an investor/read-only password?): use the master password of the account"
            )
        actual = self._account_environment(info)
        if actual is not self.environment:
            raise EnvironmentMismatchError(
                f"the terminal is logged in to a {actual.value} account but {self.environment.value} was declared",
                missing_input="mt5_environment",
            )
        return mask_account("mt5", str(info.login))

    async def link_warnings(self) -> list[str]:
        info = await self._run(lambda: self._mt5.terminal_info())
        if info is not None and getattr(info, "trade_allowed", True) is False:
            return [
                "Algo Trading is switched off in the MetaTrader 5 terminal; orders fail until you enable it"
            ]
        return []

    async def account(self) -> AccountState:
        info = await self._run(lambda: self._mt5.account_info())
        if info is None:
            raise BrokerUnavailable("the MT5 terminal returned no account information")
        start = self._clock.now().replace(hour=0, minute=0, second=0, microsecond=0)
        deals = await self._run(lambda: self._mt5.history_deals_get(start + self._offset, self._clock.now() + self._offset + timedelta(days=1))) or []  # fmt: skip
        out = [d for d in deals if d.entry == self._mt5.DEAL_ENTRY_OUT]
        realized = sum((_d(d.profit) + _d(d.commission) + _d(d.swap) for d in out), ZERO)
        balance, equity = _d(info.balance), _d(info.equity)
        return AccountState(
            account_ref=mask_account("mt5", str(info.login)), venue=Venue.MT5,
            environment=self._account_environment(info), currency=str(info.currency), equity=equity,
            balance=balance, day_start_balance=balance - realized, realized_pnl_today=realized,
            floating_pnl=equity - balance, free_margin=_d(info.margin_free), as_of=self._clock.now(),
        )  # fmt: skip

    async def healthcheck(self) -> HealthStatus:
        now = self._clock.now()
        try:
            connected = await self._run(self._connected)
            info = await self._run(lambda: self._mt5.account_info())
        except Exception as exc:
            return HealthStatus(ok=False, detail=type(exc).__name__, checked_at=now)
        if not connected or info is None:
            return HealthStatus(ok=False, detail="terminal not connected", checked_at=now)
        return HealthStatus(
            ok=True, detail=f"mt5 {self._account_environment(info).value}", checked_at=now
        )

    # ---- orders ---------------------------------------------------------------------------------
    def _filling(self, info: Any) -> int:
        mode = int(getattr(info, "filling_mode", 0))
        if mode & 2:
            return int(self._mt5.ORDER_FILLING_IOC)
        if mode & 1:
            return int(self._mt5.ORDER_FILLING_FOK)
        return int(self._mt5.ORDER_FILLING_RETURN)

    def _order_from(self, *, intent: OrderIntent | None, row: Any, state: OrderState, filled: Decimal, qty: Decimal,
                    price: Decimal | None, position: str | None, client_id: str | None, side: Side,
                    instrument: str, order_id: str, when: datetime) -> Order:  # fmt: skip
        return Order(
            id=intent.id if intent else stable_uuid("mt5", client_id or order_id),
            tenant_id=intent.tenant_id if intent else self._tenant,
            intent_id=intent.id if intent else stable_uuid("mt5-intent", client_id or order_id),
            venue_order_id=order_id, instrument=instrument, side=side, qty=qty if qty > 0 else D("0.00000001"),
            filled_qty=min(filled, qty), state=state, client_order_id=client_id,
            avg_fill_price=price if filled > 0 and price else None, position_id=position if filled > 0 else None,
            created_at=when, updated_at=when,
        )  # fmt: skip

    async def place_order(self, intent: OrderIntent) -> Order:
        if intent.environment is not self.environment:
            raise BrokerRejected("environment_mismatch")
        spec = await self.instrument_spec(intent.instrument)
        if (
            intent.qty < spec.min_qty
            or intent.qty > spec.max_qty
            or (intent.qty / spec.lot_step) != (intent.qty / spec.lot_step).to_integral_value()
        ):
            raise BrokerRejected("invalid_quantity")
        client_id = venue_client_id(intent.idempotency_key, "mt5")
        existing = await self.order_by_client_id(
            client_id
        )  # the comment is not unique at the venue
        if existing is not None:
            return existing
        name = spec.venue_symbol
        tick = await self.quote(intent.instrument)
        price = tick.ask if intent.side is Side.BUY else tick.bid
        info = await self._run(lambda: self._mt5.symbol_info(name))
        request = {
            "action": self._mt5.TRADE_ACTION_DEAL, "symbol": name, "volume": float(intent.qty),
            "type": self._mt5.ORDER_TYPE_BUY if intent.side is Side.BUY else self._mt5.ORDER_TYPE_SELL,
            "price": float(price), "sl": float(intent.sl), "tp": float(intent.tp) if intent.tp is not None else 0.0,
            "deviation": self._deviation, "magic": mt5_magic(intent.strategy_id), "comment": client_id,
            "type_time": self._mt5.ORDER_TIME_GTC, "type_filling": self._filling(info),
        }  # fmt: skip
        result = await self._send(request)
        order_id = str(getattr(result, "order", "") or getattr(result, "deal", ""))
        position = await self._position_for_comment(client_id) or order_id
        filled = _d(getattr(result, "volume", 0)) if result.retcode in (_DONE, _PARTIAL) else ZERO
        state = (
            OrderState.FILLED if result.retcode == _DONE and filled >= intent.qty
            else OrderState.PARTIAL if filled > 0 else OrderState.ACKED
        )  # fmt: skip
        return self._order_from(
            intent=intent, row=result, state=state, filled=filled, qty=intent.qty, price=_d(result.price) or None,
            position=position, client_id=client_id, side=intent.side, instrument=intent.instrument,
            order_id=order_id, when=self._clock.now(),
        )  # fmt: skip

    async def _send(self, request: dict[str, Any]) -> Any:
        result = await self._run(lambda: self._mt5.order_send(request))
        if result is None:
            connected = await self._run(self._connected)
            if not connected:
                raise BrokerUnavailable("the MT5 terminal is not connected to the trade server")
            raise UnknownOutcome("the MT5 terminal gave no answer after the order was sent")
        code = int(result.retcode)
        if code in (_DONE, _PLACED, _PARTIAL):
            return result
        if code == 10024:
            raise BrokerRateLimited("MT5 rejected the request: too many requests", retry_after=1.0)
        if code in _AMBIGUOUS:
            raise UnknownOutcome(f"MT5 could not confirm the request (retcode {code})")
        if code == 10025 or code == 10026:  # no changes / autotrading disabled by server
            raise BrokerRejected("trading_disabled" if code == 10026 else "venue_no_change")
        reason = _REJECT.get(code)
        raise BrokerRejected(
            reason or f"venue_{code}",
            None if reason else f"MT5 refused the request (retcode {code}).",
        )

    async def order_by_client_id(self, client_id: str) -> Order | None:
        pos = await self._run(lambda: self._mt5.positions_get())
        for p in pos or []:
            if p.comment == client_id:
                return await self._order_for_position(p, client_id)
        end = self._clock.now() + self._offset + timedelta(days=1)
        deals = (
            await self._run(lambda: self._mt5.history_deals_get(end - timedelta(days=14), end))
            or []
        )
        for d in deals:
            if d.comment == client_id and d.entry == self._mt5.DEAL_ENTRY_IN:
                side = Side.BUY if d.type == self._mt5.DEAL_TYPE_BUY else Side.SELL
                return self._order_from(
                    intent=None, row=d, state=OrderState.FILLED, filled=_d(d.volume), qty=_d(d.volume),
                    price=_d(d.price), position=str(d.position_id), client_id=client_id, side=side,
                    instrument=self._canonical(d.symbol), order_id=str(d.order), when=self._server_time(d.time),
                )  # fmt: skip
        pending = await self._run(lambda: self._mt5.orders_get())
        for o in pending or []:
            if o.comment == client_id:
                return self._order_from(
                    intent=None, row=o, state=OrderState.ACKED, filled=ZERO, qty=_d(o.volume_initial), price=None,
                    position=None, client_id=client_id,
                    side=Side.BUY if o.type in (self._mt5.ORDER_TYPE_BUY, self._mt5.ORDER_TYPE_BUY_LIMIT) else Side.SELL,
                    instrument=self._canonical(o.symbol), order_id=str(o.ticket), when=self._server_time(o.time_setup),
                )  # fmt: skip
        return None

    async def _order_for_position(self, p: Any, client_id: str) -> Order:
        return self._order_from(
            intent=None, row=p, state=OrderState.FILLED, filled=_d(p.volume), qty=_d(p.volume), price=_d(p.price_open),
            position=str(p.ticket), client_id=client_id,
            side=Side.BUY if p.type == self._mt5.POSITION_TYPE_BUY else Side.SELL,
            instrument=self._canonical(p.symbol), order_id=str(p.identifier), when=self._server_time(p.time),
        )  # fmt: skip

    async def _position_for_comment(self, client_id: str) -> str | None:
        for p in await self._run(lambda: self._mt5.positions_get()) or []:
            if p.comment == client_id:
                return str(p.ticket)
        return None

    async def orders(self) -> Sequence[Order]:
        out: list[Order] = []
        for o in await self._run(lambda: self._mt5.orders_get()) or []:
            out.append(
                self._order_from(
                    intent=None,
                    row=o,
                    state=OrderState.ACKED,
                    filled=ZERO,
                    qty=_d(o.volume_initial),
                    price=None,
                    position=None,
                    client_id=o.comment or None,
                    side=Side.BUY
                    if o.type in (self._mt5.ORDER_TYPE_BUY, self._mt5.ORDER_TYPE_BUY_LIMIT)
                    else Side.SELL,
                    instrument=self._canonical(o.symbol),
                    order_id=str(o.ticket),
                    when=self._server_time(o.time_setup),
                )
            )
        return out

    async def cancel(self, venue_order_id: str) -> Order:
        pending = [
            o
            for o in await self._run(lambda: self._mt5.orders_get()) or []
            if str(o.ticket) == venue_order_id
        ]
        if not pending:
            raise BrokerRejected("unknown_order")
        o = pending[0]
        await self._send({"action": self._mt5.TRADE_ACTION_REMOVE, "order": int(o.ticket)})
        return self._order_from(
            intent=None, row=o, state=OrderState.CANCELLED, filled=ZERO, qty=_d(o.volume_initial), price=None,
            position=None, client_id=o.comment or None, side=Side.BUY, instrument=self._canonical(o.symbol),
            order_id=venue_order_id, when=self._clock.now(),
        )  # fmt: skip

    # ---- positions ------------------------------------------------------------------------------
    def _position_view(self, p: Any) -> Position:
        magic = int(p.magic)
        tags = (mt5_position_tag(magic),) if is_mt5_system_magic(magic) else ()
        return Position(
            id=str(p.ticket), instrument=self._canonical(p.symbol), venue=Venue.MT5,
            side=Side.BUY if p.type == self._mt5.POSITION_TYPE_BUY else Side.SELL, qty=_d(p.volume),
            entry_price=_d(p.price_open), sl=_d(p.sl) if _d(p.sl) > 0 else None, tp=_d(p.tp) if _d(p.tp) > 0 else None,
            unrealized_pnl=_d(p.profit) + _d(p.swap), opened_at=self._server_time(p.time), tags=tags,
        )  # fmt: skip

    async def positions(self) -> Sequence[Position]:
        rows = await self._run(lambda: self._mt5.positions_get())
        if rows is None:
            raise BrokerUnavailable("the MT5 terminal returned no position list")
        return [self._position_view(p) for p in rows]

    async def _raw_position(self, position_id: str) -> Any:
        try:
            ticket = int(position_id)
        except ValueError:
            raise BrokerRejected("unknown_position") from None
        rows = await self._run(lambda: self._mt5.positions_get(ticket=ticket))
        if not rows:
            raise BrokerRejected("unknown_position")
        return rows[0]

    async def modify_stops(
        self, position_id: str, sl: Decimal | None, tp: Decimal | None
    ) -> Position:
        p = await self._raw_position(position_id)
        request = {
            "action": self._mt5.TRADE_ACTION_SLTP, "position": int(p.ticket), "symbol": p.symbol,
            "sl": float(sl) if sl is not None else float(p.sl), "tp": float(tp) if tp is not None else float(p.tp),
            "magic": int(p.magic),
        }  # fmt: skip
        try:
            await self._send(request)
        except BrokerRejected as exc:
            if exc.reason != "venue_no_change":
                raise
        return self._position_view(await self._raw_position(position_id))

    async def _close(self, p: Any, qty: Decimal, comment: str) -> Order:
        tick = await self._run(lambda: self._mt5.symbol_info_tick(p.symbol))
        info = await self._run(lambda: self._mt5.symbol_info(p.symbol))
        if tick is None:
            raise BrokerUnavailable(f"no quote for {p.symbol}")
        buy = p.type == self._mt5.POSITION_TYPE_BUY
        request = {
            "action": self._mt5.TRADE_ACTION_DEAL, "symbol": p.symbol, "position": int(p.ticket), "volume": float(qty),
            "type": self._mt5.ORDER_TYPE_SELL if buy else self._mt5.ORDER_TYPE_BUY,
            "price": float(tick.bid if buy else tick.ask), "deviation": self._deviation, "magic": int(p.magic),
            "comment": comment, "type_time": self._mt5.ORDER_TIME_GTC, "type_filling": self._filling(info),
        }  # fmt: skip
        result = await self._send(request)
        return self._order_from(
            intent=None, row=result, state=OrderState.FILLED, filled=qty, qty=qty, price=_d(result.price),
            position=str(p.ticket), client_id=None, side=Side.SELL if buy else Side.BUY,
            instrument=self._canonical(p.symbol), order_id=str(getattr(result, "order", "") or ""), when=self._clock.now(),
        )  # fmt: skip

    async def reduce_position(self, position_id: str, qty: Decimal) -> Order:
        p = await self._raw_position(position_id)
        spec = await self.instrument_spec(self._canonical(p.symbol))
        if (
            qty <= 0
            or qty >= _d(p.volume)
            or (qty / spec.lot_step) != (qty / spec.lot_step).to_integral_value()
        ):
            raise BrokerRejected("invalid_quantity")
        return await self._close(p, qty, CLOSE_COMMENT)

    async def close_position(self, position_id: str) -> Order:
        p = await self._raw_position(position_id)
        return await self._close(p, _d(p.volume), CLOSE_COMMENT)

    async def close_tagged(self, tag: str) -> Sequence[CloseResult]:
        results: list[CloseResult] = []
        for p in await self._run(lambda: self._mt5.positions_get()) or []:
            tags = self._position_view(p).tags
            if not (tag in tags or (tag == "*" and any(is_system_tag(t) for t in tags))):
                continue
            try:
                await self._close(p, _d(p.volume), CLOSE_COMMENT)
                results.append(CloseResult(position_id=str(p.ticket), closed=True))
            except Exception as exc:  # report per position, never abort the sweep
                results.append(
                    CloseResult(position_id=str(p.ticket), closed=False, error=type(exc).__name__)
                )
        return results

    # ---- history (outcome sync) -----------------------------------------------------------------
    async def close_info(
        self, venue_position_id: str, since: datetime | None = None
    ) -> CloseInfo | None:
        try:
            ticket = int(venue_position_id)
        except ValueError:
            return None
        start = (
            (since or self._clock.now() - timedelta(days=30)) + self._offset - timedelta(minutes=1)
        )
        end = self._clock.now() + self._offset + timedelta(days=1)
        deals = (
            await self._run(lambda: self._mt5.history_deals_get(start, end, position=ticket)) or []
        )
        outs = [d for d in deals if d.entry == self._mt5.DEAL_ENTRY_OUT]
        if not outs:
            return None
        ins = [d for d in deals if d.entry == self._mt5.DEAL_ENTRY_IN]
        gross = sum((_d(d.profit) + _d(d.swap) for d in outs), ZERO)
        fees = -sum((_d(d.commission) + _d(getattr(d, "fee", 0)) for d in deals), ZERO)
        last = max(outs, key=lambda d: d.time)
        reasons = {
            self._mt5.DEAL_REASON_SL: "sl",
            self._mt5.DEAL_REASON_TP: "tp",
            self._mt5.DEAL_REASON_SO: "liquidation",
        }
        _ = ins
        return CloseInfo(
            price=_d(last.price), pnl=gross, fees=max(fees, ZERO), reason=reasons.get(last.reason, "closed"),
            closed_at=self._server_time(last.time),
        )  # fmt: skip
