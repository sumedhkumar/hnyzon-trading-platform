"""A stateful fake of the ``MetaTrader5`` Python module (the API surface Mt5Broker uses).

Hedging account, symbol suffix ("XAUUSDm" exists, "XAUUSD" does not), comments are NOT unique, retcodes as in
the official constants, ``order_send`` can return None after executing (lost answer) or when disconnected.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace as NS
from typing import Any

from app.core.clock import FakeClock

D = Decimal
SERVER_SUFFIX = "m"


class FakeMt5:
    # constants (official values)
    TRADE_ACTION_DEAL, TRADE_ACTION_SLTP, TRADE_ACTION_REMOVE = 1, 6, 8
    ORDER_TYPE_BUY, ORDER_TYPE_SELL, ORDER_TYPE_BUY_LIMIT = 0, 1, 2
    POSITION_TYPE_BUY, POSITION_TYPE_SELL = 0, 1
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    DEAL_ENTRY_IN, DEAL_ENTRY_OUT = 0, 1
    DEAL_TYPE_BUY, DEAL_TYPE_SELL = 0, 1
    DEAL_REASON_CLIENT, DEAL_REASON_EXPERT, DEAL_REASON_SL, DEAL_REASON_TP, DEAL_REASON_SO = (
        0,
        3,
        4,
        5,
        6,
    )
    ACCOUNT_TRADE_MODE_DEMO, ACCOUNT_TRADE_MODE_REAL = 0, 2

    def __init__(self, clock: FakeClock, *, demo: bool = True) -> None:
        self.clock = clock
        self.demo = demo
        self.connected = True
        self.lose_next_answer = False
        self.force_retcode: int | None = None
        self.filling_mode = 2
        self.calls: list[str] = []
        self.bid, self.ask = D("2000.00"), D("2000.30")
        self.balance = D("10000")
        self.account_login = 5012345
        self.accounts: dict[int, tuple[str, str]] | None = (
            None  # login -> (password, server); None accepts any
        )
        self.terminal_missing = False
        self.trade_allowed = True
        self.account_trade_allowed = True
        self.initialized = False
        self.login_args: list[tuple[Any, ...]] = []
        self._positions: dict[int, NS] = {}
        self._deals: list[NS] = []
        self._pending: list[NS] = []
        self._n = 1000

    # ---- state helpers -----------------------------------------------------------------------
    def _id(self) -> int:
        self._n += 1
        return self._n

    def _now(self) -> int:
        return int(self.clock.now().timestamp())

    def set_quote(self, bid: str, ask: str) -> None:
        self.bid, self.ask = D(bid), D(ask)

    def _deal(
        self,
        position: NS,
        entry: int,
        price: D,
        volume: D,
        reason: int,
        comment: str,
        profit: D = D(0),
    ) -> None:
        buy_leg = (position.type == self.POSITION_TYPE_BUY) == (entry == self.DEAL_ENTRY_IN)
        self._deals.append(NS(
            ticket=self._id(), order=self._id(), position_id=position.ticket, time=self._now(), type=self.DEAL_TYPE_BUY if buy_leg else self.DEAL_TYPE_SELL,
            entry=entry, volume=float(volume), price=float(price), profit=float(profit),
            commission=float(-D("3.5") * volume) if entry == self.DEAL_ENTRY_OUT else 0.0, swap=0.0, fee=0.0,
            reason=reason, comment=comment, symbol=position.symbol, magic=position.magic,
        ))  # fmt: skip

    def _pnl(self, p: NS, price: D, volume: D) -> D:
        sign = 1 if p.type == self.POSITION_TYPE_BUY else -1
        return (price - D(str(p.price_open))) * volume * 100 * sign

    def market_move(self, bid: str, ask: str) -> None:
        self.set_quote(bid, ask)
        for p in list(self._positions.values()):
            buy = p.type == self.POSITION_TYPE_BUY
            mark = self.bid if buy else self.ask
            sl, tp = D(str(p.sl)), D(str(p.tp))
            hit = None
            if sl and ((buy and mark <= sl) or (not buy and mark >= sl)):
                hit = (self.DEAL_REASON_SL, sl)
            elif tp and ((buy and mark >= tp) or (not buy and mark <= tp)):
                hit = (self.DEAL_REASON_TP, tp)
            if hit:
                self._close(p, D(str(p.volume)), hit[1], hit[0], "")

    def add_pending(self, comment: str = "pending-1") -> int:
        t = self._id()
        self._pending.append(
            NS(
                ticket=t,
                time_setup=self._now(),
                type=self.ORDER_TYPE_BUY_LIMIT,
                volume_initial=0.1,
                comment=comment,
                symbol="XAUUSD" + SERVER_SUFFIX,
            )
        )
        return t

    def add_manual_position(self, volume: str = "0.10") -> None:
        t = self._id()
        self._positions[t] = NS(ticket=t, identifier=t, time=self._now(), type=0, magic=0, volume=float(volume),
                                price_open=float(self.ask), sl=0.0, tp=0.0, price_current=float(self.bid), swap=0.0,
                                profit=0.0, symbol="XAUUSD" + SERVER_SUFFIX, comment="by hand")  # fmt: skip

    def _close(self, p: NS, volume: D, price: D, reason: int, comment: str) -> None:
        pnl = self._pnl(p, price, volume)
        self.balance += pnl
        self._deal(p, self.DEAL_ENTRY_OUT, price, volume, reason, comment, pnl)
        remaining = D(str(p.volume)) - volume
        if remaining <= 0:
            del self._positions[p.ticket]
        else:
            p.volume = float(remaining)

    # ---- API ---------------------------------------------------------------------------------
    def last_error(self) -> tuple[int, str]:
        return self._error

    _error: tuple[int, str] = (1, "Success")

    def _authorize(self, login: int | None, password: str | None, server: str | None) -> bool:
        if login is None:
            return True
        if self.accounts is not None and self.accounts.get(login) != (password, server):
            self._error = (-6, "Authorization failed")
            return False
        self.account_login = login
        return True

    def initialize(self, path: str | None = None, login: int | None = None, password: str | None = None,
                   server: str | None = None, timeout: int = 60000) -> bool:  # fmt: skip
        self.calls.append("initialize")
        self.login_args.append((path, login, password, server))
        if self.terminal_missing:
            self._error = (-10003, "IPC initialize failed, MetaTrader 5 x64 not found")
            return False
        if not self._authorize(login, password, server):
            return False
        self.initialized = True
        return True

    def login(self, login: int, password: str = "", server: str = "", timeout: int = 60000) -> bool:
        self.calls.append("login")
        self.login_args.append((None, login, password, server))
        return self._authorize(login, password, server)

    def shutdown(self) -> None:
        self.calls.append("shutdown")
        self.initialized = False

    def terminal_info(self) -> NS | None:
        self.calls.append("terminal_info")
        return NS(connected=self.connected, trade_allowed=self.trade_allowed)

    def account_info(self) -> NS | None:
        self.calls.append("account_info")
        if not self.connected:
            return None
        floating = sum(
            (
                self._pnl(p, self.bid if p.type == 0 else self.ask, D(str(p.volume)))
                for p in self._positions.values()
            ),
            D(0),
        )
        return NS(login=self.account_login, trade_allowed=self.account_trade_allowed, trade_mode=self.ACCOUNT_TRADE_MODE_DEMO if self.demo else self.ACCOUNT_TRADE_MODE_REAL,
                  balance=float(self.balance), equity=float(self.balance + floating), margin_free=float(self.balance * D("0.9")),
                  currency="USD")  # fmt: skip

    def symbol_info(self, name: str) -> NS | None:
        self.calls.append("symbol_info")
        if name != "XAUUSD" + SERVER_SUFFIX:
            return None
        return NS(name=name, trade_tick_size=0.01, trade_tick_value=1.0, volume_min=0.01, volume_max=100.0,
                  volume_step=0.01, trade_contract_size=100.0, filling_mode=self.filling_mode, digits=2)  # fmt: skip

    def symbol_select(self, name: str, enable: bool) -> bool:
        return True

    def symbol_info_tick(self, name: str) -> NS | None:
        self.calls.append("symbol_info_tick")
        if name != "XAUUSD" + SERVER_SUFFIX or not self.connected:
            return None
        return NS(bid=float(self.bid), ask=float(self.ask), time=self._now())

    def positions_get(
        self, symbol: str | None = None, ticket: int | None = None
    ) -> tuple[NS, ...] | None:
        self.calls.append("positions_get")
        if not self.connected:
            return None
        rows = list(self._positions.values())
        if ticket is not None:
            rows = [p for p in rows if p.ticket == ticket]
        for p in rows:
            p.price_current = float(self.bid if p.type == 0 else self.ask)
            p.profit = float(self._pnl(p, D(str(p.price_current)), D(str(p.volume))))
        return tuple(rows)

    def orders_get(self) -> tuple[NS, ...]:
        return tuple(self._pending)

    def history_deals_get(
        self, start: datetime, end: datetime, position: int | None = None
    ) -> tuple[NS, ...]:
        lo, hi = start.timestamp(), end.timestamp()
        rows = [d for d in self._deals if lo <= d.time <= hi]
        if position is not None:
            rows = [d for d in rows if d.position_id == position]
        return tuple(rows)

    def order_send(self, request: dict[str, Any]) -> NS | None:
        self.calls.append("order_send")
        if not self.connected:
            return None
        action = request["action"]
        if self.force_retcode is not None:
            code, self.force_retcode = self.force_retcode, None
            return self._res(code)
        result = self._execute(request, action)
        if self.lose_next_answer:
            self.lose_next_answer = False
            return None
        return result

    def _res(self, code: int, **kw: Any) -> NS:
        return NS(retcode=code, order=kw.get("order", 0), deal=kw.get("deal", 0), volume=kw.get("volume", 0.0),
                  price=kw.get("price", 0.0), comment="x", request_id=1)  # fmt: skip

    def _execute(self, r: dict[str, Any], action: int) -> NS:
        if action == self.TRADE_ACTION_REMOVE:
            self._pending = [o for o in self._pending if o.ticket != r["order"]]
            return self._res(10009)
        if action == self.TRADE_ACTION_SLTP:
            p = self._positions.get(r["position"])
            if p is None:
                return self._res(10013)
            buy = p.type == 0
            mark = self.bid if buy else self.ask
            sl, tp = D(str(r["sl"])), D(str(r["tp"]))
            if (sl and ((buy and sl >= mark) or (not buy and sl <= mark))) or (
                tp and ((buy and tp <= mark) or (not buy and tp >= mark))
            ):
                return self._res(10016)
            if (sl, tp) == (D(str(p.sl)), D(str(p.tp))):
                return self._res(10025)
            p.sl, p.tp = float(sl), float(tp)
            return self._res(10009)
        volume = D(str(r["volume"]))
        if volume < D("0.01") or volume > 100 or (volume / D("0.01")) % 1 != 0:
            return self._res(10014)
        if "position" in r:  # closing leg
            p = self._positions.get(r["position"])
            if p is None:
                return self._res(10013)
            if volume > D(str(p.volume)):
                return self._res(10014)
            buy = p.type == 0
            price = self.bid if buy else self.ask
            self._close(p, volume, price, self.DEAL_REASON_CLIENT, r.get("comment", ""))
            return self._res(10009, order=self._n, volume=float(volume), price=float(price))
        buy = r["type"] == self.ORDER_TYPE_BUY
        price = self.ask if buy else self.bid
        sl, tp = D(str(r["sl"])), D(str(r["tp"]))
        if (sl and ((buy and sl >= price) or (not buy and sl <= price))) or (
            tp and ((buy and tp <= price) or (not buy and tp >= price))
        ):
            return self._res(10016)
        if price * volume * 100 > self.balance * 100:
            return self._res(10019)
        t = self._id()
        self._positions[t] = NS(ticket=t, identifier=t, time=self._now(), type=0 if buy else 1, magic=r["magic"],
                                volume=float(volume), price_open=float(price), sl=float(sl), tp=float(tp),
                                price_current=float(price), swap=0.0, profit=0.0, symbol=r["symbol"], comment=r.get("comment", ""))  # fmt: skip
        self._deal(
            self._positions[t],
            self.DEAL_ENTRY_IN,
            price,
            volume,
            self.DEAL_REASON_EXPERT,
            r.get("comment", ""),
        )
        return self._res(10009, order=t, deal=self._n, volume=float(volume), price=float(price))


def utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=UTC)
