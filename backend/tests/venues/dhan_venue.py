"""A stateful fake of the DhanHQ v2 REST endpoints the adapter uses (doc-derived shapes, NOT live-verified).

Models super orders with target/stop-loss legs, position netting (closed rows linger with netQty 0 like the real
book does until end of day), correlation ids that are NOT unique (as on the real venue), and lost responses.
"""

from __future__ import annotations

import json
from datetime import timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx

from app.core.clock import FakeClock

D = Decimal
IST = timezone(timedelta(hours=5, minutes=30))
TOKEN, CLIENT_ID = "dhan-token-SECRET-0123456789", "1000000042"
SECURITY = {"RELIANCE": ("NSE_EQ", "2885", D(1)), "HDFCBANK": ("NSE_EQ", "1333", D(1))}
LOT = {"35001": 75}


class FakeDhan:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.quotes: dict[str, tuple[D, D]] = {
            "2885": (D("2900.10"), D("2900.15")),
            "1333": (D("1500.00"), D("1500.05")),
            "35001": (D("23000.00"), D("23000.10")),
        }
        self.supers: list[dict[str, Any]] = []
        self.orders: list[dict[str, Any]] = []
        self.positions: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.trades: list[dict[str, Any]] = []
        self.sod_limit = D("500000")
        self.requests: list[tuple[str, str]] = []
        self.down = False
        self.drop_next_write = False
        self.status_next: tuple[int, dict[str, Any]] | None = None
        self._n = 0

    # ---- helpers -----------------------------------------------------------------------------
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def _id(self) -> str:
        self._n += 1
        return str(112_000_000 + self._n)

    def _stamp(self) -> str:
        return self.clock.now().astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")

    def set_quote(self, security: str, bid: str, ask: str) -> None:
        self.quotes[security] = (D(bid), D(ask))

    def market_move(self, security: str, bid: str, ask: str) -> None:
        self.set_quote(security, bid, ask)
        b, a = self.quotes[security]
        for row in self.supers:
            if row["securityId"] != security or row["orderStatus"] != "TRADED":
                continue
            pos = self.positions.get((row["exchangeSegment"], security, row["productType"]))
            if pos is None or pos["netQty"] == 0:
                continue
            legs = {
                leg["legName"]: leg for leg in row["legDetails"] if leg["orderStatus"] == "PENDING"
            }
            long = row["transactionType"] == "BUY"
            mark = b if long else a
            sl, tp = legs.get("STOP_LOSS_LEG"), legs.get("TARGET_LEG")
            hit = None
            if sl and (
                (long and mark <= D(str(sl["price"]))) or (not long and mark >= D(str(sl["price"])))
            ):
                hit = sl
            elif tp and (
                (long and mark >= D(str(tp["price"]))) or (not long and mark <= D(str(tp["price"])))
            ):
                hit = tp
            if hit is not None:
                price = D(str(hit["price"]))
                self._trade("SELL" if long else "BUY", row, abs(pos["netQty"]), price)
                hit["orderStatus"] = "TRIGGERED"
                row["orderStatus"] = "CLOSED"
                for leg in row["legDetails"]:
                    if leg is not hit and leg["orderStatus"] == "PENDING":
                        leg["orderStatus"] = "CANCELLED"

    def add_manual_position(self, security: str, qty: int, avg: str) -> None:
        seg = "NSE_EQ"
        self.positions[(seg, security, "INTRADAY")] = self._pos_row(
            seg, security, "INTRADAY", qty, D(avg), D(0)
        )
        self.positions[(seg, security, "INTRADAY")].update(
            positionType="LONG" if qty > 0 else "SHORT"
        )

    def _pos_row(
        self, seg: str, sec: str, product: str, net: int, buy_avg: D, sell_avg: D
    ) -> dict[str, Any]:
        return {"dhanClientId": CLIENT_ID, "tradingSymbol": "X", "securityId": sec, "exchangeSegment": seg,
                "productType": product, "netQty": net, "buyAvg": str(buy_avg), "sellAvg": str(sell_avg),
                "costPrice": str(buy_avg if net >= 0 else sell_avg), "realizedProfit": "0", "unrealizedProfit": "0",
                "positionType": "LONG" if net > 0 else "SHORT" if net < 0 else "CLOSED", "multiplier": 1}  # fmt: skip

    def _trade(self, side: str, row: dict[str, Any], qty: int, price: D) -> None:
        key = (row["exchangeSegment"], row["securityId"], row["productType"])
        pos = self.positions.get(key) or self._pos_row(*key[:1], key[1], key[2], 0, D(0), D(0))
        pos = self.positions.setdefault(key, pos)
        signed = qty if side == "BUY" else -qty
        before = pos["netQty"]
        if before != 0 and (before > 0) != (signed > 0):  # reducing: realise P&L
            closing = min(abs(before), qty)
            entry = D(pos["buyAvg"]) if before > 0 else D(pos["sellAvg"])
            pnl = (price - entry) * closing * (1 if before > 0 else -1)
            pos["realizedProfit"] = str(D(pos["realizedProfit"]) + pnl)
        else:
            avg_key = "buyAvg" if side == "BUY" else "sellAvg"
            total = abs(before) + qty
            pos[avg_key] = (
                str((D(pos[avg_key]) * abs(before) + price * qty) / total)
                if before != 0
                else str(price)
            )
        pos["netQty"] = before + signed
        pos["positionType"] = (
            "LONG" if pos["netQty"] > 0 else "SHORT" if pos["netQty"] < 0 else "CLOSED"
        )
        self.trades.append({"orderId": row.get("orderId", ""), "exchangeSegment": row["exchangeSegment"],
                            "securityId": row["securityId"], "productType": row["productType"], "transactionType": side,
                            "tradedQuantity": qty, "tradedPrice": str(price), "createTime": self._stamp(),
                            "brokerageCharges": "20", "stt": "5"})  # fmt: skip

    def _upl(self, p: dict[str, Any]) -> D:
        b, a = self.quotes[p["securityId"]]
        if p["netQty"] > 0:
            return (b - D(p["buyAvg"])) * p["netQty"]
        if p["netQty"] < 0:
            return (D(p["sellAvg"]) - a) * -p["netQty"]
        return D(0)

    # ---- http --------------------------------------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v2")
        self.requests.append((request.method, path))
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        if (
            request.headers.get("access-token") != TOKEN
            or request.headers.get("client-id") != CLIENT_ID
        ):
            return httpx.Response(401, json={"errorType": "Invalid_Authentication", "errorCode": "DH-901", "errorMessage": "Client ID or user generated access token is invalid"})  # fmt: skip
        if self.status_next is not None:
            (code, body), self.status_next = self.status_next, None
            return httpx.Response(code, json=body)
        body = json.loads(request.content) if request.content else {}
        response = self._route(request.method, path, body)
        if (
            request.method in ("POST", "PUT", "DELETE")
            and not path.startswith("/marketfeed")
            and self.drop_next_write
        ):
            self.drop_next_write = False
            raise httpx.ReadTimeout("response lost", request=request)
        return response

    @staticmethod
    def _error(code: str, message: str, status: int = 400) -> httpx.Response:
        return httpx.Response(
            status, json={"errorType": "Order_Error", "errorCode": code, "errorMessage": message}
        )

    def _route(self, method: str, path: str, b: dict[str, Any]) -> httpx.Response:
        if path == "/marketfeed/quote":
            seg, ids = next(iter(b.items()))
            sid = str(ids[0])
            bid, ask = self.quotes[sid]
            ltt = self.clock.now().astimezone(IST).strftime("%d/%m/%Y %H:%M:%S")
            return httpx.Response(200, json={"status": "success", "data": {seg: {sid: {
                "last_trade_time": ltt, "last_price": float(bid),
                "depth": {"buy": [{"price": float(bid), "quantity": 100, "orders": 3}],
                          "sell": [{"price": float(ask), "quantity": 100, "orders": 3}]}}}}})  # fmt: skip
        if path == "/fundlimit":
            used = (
                sum((abs(D(p["buyAvg"]) * p["netQty"]) for p in self.positions.values()), D(0)) / 5
            )
            return httpx.Response(200, json={"dhanClientId": CLIENT_ID, "availabelBalance": float(self.sod_limit - used),
                                             "sodLimit": float(self.sod_limit), "utilizedAmount": float(used)})  # fmt: skip
        if path == "/positions" and method == "GET":
            rows = []
            for p in self.positions.values():
                rows.append({**p, "unrealizedProfit": str(self._upl(p))})
            return httpx.Response(200, json=rows)
        if path == "/trades":
            return httpx.Response(200, json=self.trades)
        if path == "/super/orders" and method == "GET":
            return httpx.Response(200, json=self.supers)
        if path == "/super/orders" and method == "POST":
            return self._create_super(b)
        if path.startswith("/super/orders/") and method == "PUT":
            return self._modify_super(path.rsplit("/", 1)[1], b)
        if path.startswith("/super/orders/") and method == "DELETE":
            _, _, _, oid, leg = path.split("/")
            return self._cancel_super(oid, leg)
        if path == "/orders" and method == "POST":
            return self._create_plain(b)
        if path.startswith("/orders/external/"):
            cid = path.rsplit("/", 1)[1]
            row = next((o for o in self.orders if o["correlationId"] == cid), None)
            return (
                httpx.Response(200, json=row)
                if row
                else httpx.Response(404, json={"errorCode": "DH-905"})
            )
        return httpx.Response(404, json={"errorCode": "DH-905", "errorMessage": "no such endpoint"})

    def _create_super(self, b: dict[str, Any]) -> httpx.Response:
        sid, seg = b["securityId"], b["exchangeSegment"]
        qty, side = int(b["quantity"]), b["transactionType"]
        lot = LOT.get(sid, 1)
        if qty <= 0 or qty % lot != 0:
            return self._error("DH-906", "Invalid quantity: must be a multiple of the lot size")
        bid, ask = self.quotes[sid]
        price = ask if side == "BUY" else bid
        sl, tp = D(str(b["stopLossPrice"])), D(str(b["targetPrice"]))
        if (side == "BUY" and (sl >= price or tp <= price)) or (
            side == "SELL" and (sl <= price or tp >= price)
        ):
            return self._error(
                "DH-906", "Stop loss or target price invalid for the transaction type"
            )
        if price * qty > self.sod_limit * 10:
            return self._error("DH-906", "Insufficient margin available")
        oid = self._id()
        row = {"dhanClientId": CLIENT_ID, "orderId": oid, "correlationId": b.get("correlationId", ""), "orderStatus": "TRADED",
               "transactionType": side, "exchangeSegment": seg, "productType": b["productType"], "orderType": b["orderType"],
               "tradingSymbol": "RELIANCE", "securityId": sid, "quantity": qty, "filledQty": qty,
               "averageTradedPrice": str(price), "createTime": self._stamp(), "updateTime": self._stamp(),
               "legName": "ENTRY_LEG", "legDetails": [
                   {"orderId": oid + "T", "legName": "TARGET_LEG", "price": float(tp), "orderStatus": "PENDING"},
                   {"orderId": oid + "S", "legName": "STOP_LOSS_LEG", "price": float(sl), "orderStatus": "PENDING"}]}  # fmt: skip
        self.supers.append(row)
        self._trade(side, row, qty, price)
        return httpx.Response(200, json={"orderId": oid, "orderStatus": "TRADED"})

    def _modify_super(self, oid: str, b: dict[str, Any]) -> httpx.Response:
        row = next((r for r in self.supers if r["orderId"] == oid), None)
        if row is None:
            return self._error("DH-905", "order not found")
        leg = next(
            (
                x
                for x in row["legDetails"]
                if x["legName"] == b["legName"] and x["orderStatus"] == "PENDING"
            ),
            None,
        )
        if leg is None:
            return self._error("DH-906", "leg cannot be modified")
        new = b.get("stopLossPrice", b.get("targetPrice"))
        bid, ask = self.quotes[row["securityId"]]
        long = row["transactionType"] == "BUY"
        mark = bid if long else ask
        if (
            leg["legName"] == "STOP_LOSS_LEG"
            and ((long and new >= mark) or (not long and new <= mark))
        ) or (
            leg["legName"] == "TARGET_LEG"
            and ((long and new <= mark) or (not long and new >= mark))
        ):
            return self._error("DH-906", "trigger price invalid for the current market")
        leg["price"] = new
        return httpx.Response(200, json={"orderId": oid, "orderStatus": "TRANSIT"})

    def _cancel_super(self, oid: str, leg: str) -> httpx.Response:
        row = next((r for r in self.supers if r["orderId"] == oid), None)
        if row is None:
            return self._error("DH-905", "order not found")
        for x in row["legDetails"]:
            if x["orderStatus"] == "PENDING":
                x["orderStatus"] = "CANCELLED"
        return httpx.Response(202, json={"orderId": oid, "orderStatus": "CANCELLED"})

    def _create_plain(self, b: dict[str, Any]) -> httpx.Response:
        sid, seg = b["securityId"], b["exchangeSegment"]
        key = (seg, sid, b["productType"])
        pos = self.positions.get(key)
        side, qty = b["transactionType"], int(b["quantity"])
        if pos is None or pos["netQty"] == 0:
            return self._error("DH-906", "no position to square off for this product")
        if (side == "SELL" and pos["netQty"] < 0) or (side == "BUY" and pos["netQty"] > 0):
            return self._error("DH-906", "order would increase the position")
        if qty > abs(pos["netQty"]):
            return self._error("DH-906", "Invalid quantity: exceeds the open position")
        bid, ask = self.quotes[sid]
        price = bid if side == "SELL" else ask
        oid = self._id()
        row = {**b, "orderId": oid, "orderStatus": "TRADED", "filledQty": qty, "averageTradedPrice": str(price),
               "createTime": self._stamp(), "updateTime": self._stamp(), "tradingSymbol": "RELIANCE"}  # fmt: skip
        self.orders.append(row)
        self._trade(side, row, qty, price)
        return httpx.Response(200, json={"orderId": oid, "orderStatus": "TRADED"})
