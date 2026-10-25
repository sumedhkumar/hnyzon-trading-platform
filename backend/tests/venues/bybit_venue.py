"""A stateful fake of the Bybit v5 REST API (the endpoints the adapter uses), served via httpx.MockTransport.

It VERIFIES the HMAC signature and recv window like the real exchange, keeps orders/positions/executions/
closed-pnl, and can lose responses (order created, answer dropped) to prove the unknown-outcome protocol.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl

import httpx

from app.core.clock import FakeClock

D = Decimal
KEY, SECRET = "TESTKEY-abcdef", "TESTSECRET-0123456789"
FEE = D("0.00055")
STEPS = {"BTCUSDT": (D("0.001"), D("100"), D("0.1")), "ETHUSDT": (D("0.01"), D("1000"), D("0.01"))}


def _ok(result: Any, now_ms: int) -> httpx.Response:
    return httpx.Response(
        200, json={"retCode": 0, "retMsg": "OK", "result": result, "time": now_ms}
    )


def _err(code: int, msg: str, now_ms: int) -> httpx.Response:
    return httpx.Response(200, json={"retCode": code, "retMsg": msg, "result": {}, "time": now_ms})


class FakeBybit:
    def __init__(self, clock: FakeClock, *, uid: str = "13765432") -> None:
        self.clock, self.uid = clock, uid
        self.quotes: dict[str, tuple[D, D]] = {
            "BTCUSDT": (D("60000"), D("60000.5")),
            "ETHUSDT": (D("3000"), D("3000.1")),
        }
        self.balance = D("10000")
        self.orders: dict[str, dict[str, Any]] = {}
        self.by_link: dict[str, str] = {}
        self.positions: dict[str, dict[str, Any]] = {}
        self.executions: list[dict[str, Any]] = []
        self.closed_pnl: list[dict[str, Any]] = []
        self.permissions: dict[str, list[str]] = {
            "ContractTrade": ["Order", "Position"],
            "Wallet": ["AccountTransfer"],
        }
        self.read_only = 0
        self.requests: list[tuple[str, str]] = []
        self.down = False  # connection refused
        self.drop_next_write = False  # apply the write, then lose the response (read timeout)
        self.http_status_next: int | None = None
        self.code_next: tuple[int, str] | None = None
        self._n = 0

    # ---- helpers -----------------------------------------------------------------------------
    def _id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}{self._n:06d}"

    def _now_ms(self) -> int:
        return int(self.clock.now().timestamp() * 1000)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def set_quote(self, symbol: str, bid: str, ask: str) -> None:
        self.quotes[symbol] = (D(bid), D(ask))

    def add_manual_position(self, symbol: str, side: str, size: str, entry: str) -> None:
        self.positions[symbol] = {
            "symbol": symbol, "side": side, "size": D(size), "avgPrice": D(entry), "stopLoss": D(0),
            "takeProfit": D(0), "createdTime": self._now_ms(),
        }  # fmt: skip
        self.executions.insert(
            0, self._exec(symbol, side, D(size), D(entry), "", self._id("O"), D(0))
        )

    def _exec(
        self, symbol: str, side: str, qty: D, price: D, link: str, order_id: str, closed: D
    ) -> dict[str, Any]:
        return {
            "symbol": symbol, "side": side, "execQty": str(qty), "execPrice": str(price), "orderLinkId": link,
            "orderId": order_id, "execType": "Trade", "closedSize": str(closed), "execTime": str(self._now_ms()),
        }  # fmt: skip

    def market_move(self, symbol: str, bid: str, ask: str) -> None:
        """Move the market and fire stops like the exchange would."""
        self.set_quote(symbol, bid, ask)
        pos = self.positions.get(symbol)
        if pos is None:
            return
        b, a = self.quotes[symbol]
        mark = b if pos["side"] == "Buy" else a
        sl, tp = pos["stopLoss"], pos["takeProfit"]
        hit = None
        if pos["side"] == "Buy":
            hit = "sl" if sl and mark <= sl else "tp" if tp and mark >= tp else None
        else:
            hit = "sl" if sl and mark >= sl else "tp" if tp and mark <= tp else None
        if hit:
            level = sl if hit == "sl" else tp
            self._close(symbol, pos["size"], level, "")

    def _close(self, symbol: str, qty: D, price: D, link: str) -> None:
        pos = self.positions[symbol]
        sign = 1 if pos["side"] == "Buy" else -1
        gross = (price - pos["avgPrice"]) * qty * sign
        open_fee, close_fee = pos["avgPrice"] * qty * FEE, price * qty * FEE
        net = gross - open_fee - close_fee
        self.balance += net
        close_side = "Sell" if pos["side"] == "Buy" else "Buy"
        oid = self._id("O")
        self.executions.insert(0, self._exec(symbol, close_side, qty, price, link, oid, qty))
        self.closed_pnl.insert(0, {
            "symbol": symbol, "side": close_side, "qty": str(qty), "avgEntryPrice": str(pos["avgPrice"]),
            "avgExitPrice": str(price), "closedPnl": str(net), "openFee": str(open_fee), "closeFee": str(close_fee),
            "execType": "Trade", "createdTime": str(self._now_ms()), "updatedTime": str(self._now_ms()),
        })  # fmt: skip
        pos["size"] -= qty
        if pos["size"] <= 0:
            del self.positions[symbol]

    # ---- http --------------------------------------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        now_ms = self._now_ms()
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        if self.http_status_next is not None:
            code, self.http_status_next = self.http_status_next, None
            return httpx.Response(code, text="boom")
        if path == "/v5/market/time":
            return _ok({"timeSecond": str(now_ms // 1000)}, now_ms)
        if path == "/v5/market/tickers":
            sym = dict(parse_qsl(request.url.query.decode()))["symbol"]
            if sym not in self.quotes:
                return _ok({"list": []}, now_ms)
            bid, ask = self.quotes[sym]
            return _ok(
                {
                    "list": [
                        {
                            "symbol": sym,
                            "bid1Price": str(bid),
                            "ask1Price": str(ask),
                            "lastPrice": str(bid),
                        }
                    ]
                },
                now_ms,
            )
        denied = self._authenticate(request, now_ms)
        if denied is not None:
            return denied
        if self.code_next is not None:
            (code, msg), self.code_next = self.code_next, None
            return _err(code, msg, now_ms)
        is_write = request.method == "POST"
        response = self._route(request, path, now_ms)
        if is_write and self.drop_next_write:
            self.drop_next_write = False
            raise httpx.ReadTimeout("response lost", request=request)
        return response

    def _authenticate(self, request: httpx.Request, now_ms: int) -> httpx.Response | None:
        h = request.headers
        if h.get("X-BAPI-API-KEY") != KEY:
            return _err(10003, "API key is invalid.", now_ms)
        payload = (
            request.url.query.decode() if request.method == "GET" else request.content.decode()
        )
        expected = hmac.new(
            SECRET.encode(),
            f"{h['X-BAPI-TIMESTAMP']}{KEY}{h['X-BAPI-RECV-WINDOW']}{payload}".encode(),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected, h.get("X-BAPI-SIGN", "")):
            return _err(10004, "error sign!", now_ms)
        if abs(now_ms - int(h["X-BAPI-TIMESTAMP"])) > int(h["X-BAPI-RECV-WINDOW"]):
            return _err(10002, "invalid request, please check your server timestamp", now_ms)
        return None

    def _route(self, request: httpx.Request, path: str, now_ms: int) -> httpx.Response:
        q = dict(parse_qsl(request.url.query.decode()))
        body = json.loads(request.content) if request.method == "POST" and request.content else {}
        if path == "/v5/user/query-api":
            return _ok(
                {"id": self.uid, "readOnly": self.read_only, "permissions": self.permissions},
                now_ms,
            )
        if path == "/v5/account/wallet-balance":
            upl = sum((self._upl(s) for s in self.positions), D(0))
            return _ok({"list": [{"totalEquity": str(self.balance + upl), "totalWalletBalance": str(self.balance),
                                  "totalAvailableBalance": str(self.balance * D("0.9")), "totalPerpUPL": str(upl)}]}, now_ms)  # fmt: skip
        if path == "/v5/position/list":
            return _ok({"list": [self._pos_row(p) for p in self.positions.values()]}, now_ms)
        if path == "/v5/execution/list":
            return _ok({"list": self.executions[: int(q.get("limit", 100))]}, now_ms)
        if path == "/v5/position/closed-pnl":
            rows = [r for r in self.closed_pnl if r["symbol"] == q.get("symbol", r["symbol"])]
            if "startTime" in q:
                rows = [r for r in rows if int(r["createdTime"]) >= int(q["startTime"])]
            return _ok({"list": rows}, now_ms)
        if path in ("/v5/order/realtime", "/v5/order/history"):
            return _ok({"list": self._find(q, history=path.endswith("history"))}, now_ms)
        if path == "/v5/order/create":
            return self._create(body, now_ms)
        if path == "/v5/order/cancel":
            o = self.orders.get(body["orderId"])
            if o is None:
                return _err(110001, "Order does not exist", now_ms)
            o["orderStatus"] = "Cancelled"
            return _ok({"orderId": o["orderId"]}, now_ms)
        if path == "/v5/position/trading-stop":
            return self._stops(body, now_ms)
        return httpx.Response(404, text="nope")

    def _upl(self, symbol: str) -> D:
        p = self.positions[symbol]
        bid, ask = self.quotes[symbol]
        mark = bid if p["side"] == "Buy" else ask
        return (mark - p["avgPrice"]) * p["size"] * (1 if p["side"] == "Buy" else -1)

    def _pos_row(self, p: dict[str, Any]) -> dict[str, Any]:
        return {
            "symbol": p["symbol"], "side": p["side"], "size": str(p["size"]), "avgPrice": str(p["avgPrice"]),
            "stopLoss": str(p["stopLoss"]) if p["stopLoss"] else "", "takeProfit": str(p["takeProfit"]) if p["takeProfit"] else "",
            "unrealisedPnl": str(self._upl(p["symbol"])), "createdTime": str(p["createdTime"]), "positionIdx": 0,
        }  # fmt: skip

    def _find(self, q: dict[str, str], *, history: bool) -> list[dict[str, Any]]:
        rows = list(self.orders.values())
        if "orderId" in q:
            rows = [o for o in rows if o["orderId"] == q["orderId"]]
        if "orderLinkId" in q:
            rows = [o for o in rows if o["orderLinkId"] == q["orderLinkId"]]
        return rows

    def _create(self, b: dict[str, Any], now_ms: int) -> httpx.Response:
        sym, side, qty = b["symbol"], b["side"], D(b["qty"])
        link = b.get("orderLinkId", "")
        if link and link in self.by_link:
            return _err(110072, "OrderLinkedID is duplicate", now_ms)
        lo, hi, _tick = STEPS[sym]
        if qty < lo or qty > hi or qty % lo != 0:
            return _err(10001, "Qty invalid", now_ms)
        bid, ask = self.quotes[sym]
        price = ask if side == "Buy" else bid
        reduce = bool(b.get("reduceOnly"))
        sl, tp = D(b.get("stopLoss", "0")), D(b.get("takeProfit", "0"))
        if not reduce:
            if (side == "Buy" and ((sl and sl >= price) or (tp and tp <= price))) or (
                side == "Sell" and ((sl and sl <= price) or (tp and tp >= price))
            ):
                return _err(10001, "StopLoss:... should lower than base_price", now_ms)
            if price * qty > self.balance * 10:
                return _err(110007, "ab not enough for new order", now_ms)
        order_id = self._id("O")
        row = {
            "orderId": order_id, "orderLinkId": link, "symbol": sym, "side": side, "qty": str(qty),
            "cumExecQty": str(qty), "avgPrice": str(price), "orderStatus": "Filled", "reduceOnly": reduce,
            "createdTime": str(now_ms), "updatedTime": str(now_ms),
        }  # fmt: skip
        self.orders[order_id] = row
        if link:
            self.by_link[link] = order_id
        if reduce:
            pos = self.positions.get(sym)
            if pos is None:
                del self.orders[order_id]
                return _err(
                    110017, "current position is zero, cannot fix reduce-only order qty", now_ms
                )
            self._close(sym, min(qty, pos["size"]), price, link)
        else:
            self.positions[sym] = {"symbol": sym, "side": side, "size": qty, "avgPrice": price, "stopLoss": sl,
                                   "takeProfit": tp, "createdTime": now_ms}  # fmt: skip
            self.executions.insert(0, self._exec(sym, side, qty, price, link, order_id, D(0)))
        return _ok({"orderId": order_id, "orderLinkId": link}, now_ms)

    def _stops(self, b: dict[str, Any], now_ms: int) -> httpx.Response:
        pos = self.positions.get(b["symbol"])
        if pos is None:
            return _err(10001, "position not exist", now_ms)
        bid, ask = self.quotes[b["symbol"]]
        price = bid if pos["side"] == "Buy" else ask
        sl = D(b["stopLoss"]) if "stopLoss" in b else pos["stopLoss"]
        tp = D(b["takeProfit"]) if "takeProfit" in b else pos["takeProfit"]
        if (pos["side"] == "Buy" and ((sl and sl >= price) or (tp and tp <= price))) or (
            pos["side"] == "Sell" and ((sl and sl <= price) or (tp and tp >= price))
        ):
            return _err(10001, "StopLoss invalid for current price", now_ms)
        if sl == pos["stopLoss"] and tp == pos["takeProfit"]:
            return _err(34040, "not modified", now_ms)
        pos["stopLoss"], pos["takeProfit"] = sl, tp
        return _ok({}, now_ms)


def started(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)
