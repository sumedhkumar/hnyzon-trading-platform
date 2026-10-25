# Broker adapters

All adapters implement `app.core.interfaces.Broker` and are exercised by ONE conformance suite
(`backend/tests/test_broker_conformance.py`, 24 behaviours x Paper, Bybit, Dhan, MT5) against a *stateful fake of the venue*
(`backend/tests/venues/`). A new adapter is not done until it is added to `FACTORIES` there (a test enforces it).

| | Paper | Bybit v5 (USDT linear) | Dhan v2 (NSE) | MetaTrader 5 |
|---|---|---|---|---|
| Module | `brokers/paper.py` | `brokers/bybit.py` | `brokers/dhan.py` | `brokers/mt5.py` |
| Environment | PAPER | base URL: mainnet = LIVE, testnet/demo = DEMO | endpoint: api = LIVE, sandbox = DEMO | account trade mode: real = LIVE, else DEMO |
| Client order id | `hz-<hash40>` | `orderLinkId` `hz-<strategy8>-<hash24>` (36) | `correlationId` `hz<strategy8><hash15>` (25) | `comment` `hz<hash27>` (29) |
| Strategy tag | intent tag | read back from the opening order's link id | read back from the super order's correlation id | `magic` = `mt5_magic(strategy)` |
| SL/TP | simulated | on the order (`tpslMode=Full`) | super-order legs (target + stop-loss) | on the deal request |
| Position id | `PP-n` | symbol (one-way mode) | `<segment>:<securityId>:<product>` | position ticket |
| Duplicate protection | in-memory client-id map | venue-enforced `orderLinkId` | lookup before every placement | lookup before every placement |
| History (outcomes) | simulated closed trades | `/position/closed-pnl` | `/trades` (round trip) | `history_deals_get` by position |
| Credential check | n/a | permissions: **Withdraw => refused**, read-only => refused | funds call + attestation | account type + attestation |
| Live-verified | n/a | **no** (public data is) | **no** (doc-derived) | **no** (needs a terminal) |

## Safety contract every adapter honours (tested)
* Connection refused / terminal disconnected before sending => `BrokerUnavailable`, nothing placed.
* Answer lost after sending (read timeout, 5xx, empty terminal answer, ambiguous retcode) => `UnknownOutcome`; the order
  is found by `order_by_client_id` and adopted, never re-sent.
* Quantity outside min/max/step, stops on the wrong side, wrong environment => `BrokerRejected` with a stable reason code
  before or at the venue; wrong-environment orders never leave the process.
* `close_tagged("*")` closes only system-tagged positions; the user's manual positions are untouched.
* Secrets are fetched per call from `Credentials` (vault), never cached, never in `repr`, errors or logs.

## Units
* Our `qty` is lots for MT5 and Dhan index futures, units for equities and crypto. The Dhan adapter converts futures lots to
  units (`qty x lot size`) on the way out and back on the way in.
* Dhan product types: our `MIS` = Dhan `INTRADAY`, `NRML` = `MARGIN`. Default product is MIS (the broker's own 15:20 square-off
  is a backstop for the planner's 15:15); a `product:CNC` intent tag selects delivery.

## Running against real venues (never in CI)
`scripts/live_smoke_bybit.py` and `scripts/live_smoke_dhan.py` read public/market data. Order smoke tests against testnet /
sandbox / demo are deliberately manual: create trade-only keys, link them through `link_broker(...)` (which rejects
withdraw-capable Bybit keys and records the trade-only attestation for Dhan/MT5), then place the smallest order on the
demo account and confirm the lifecycle printed by `scripts/phase0_demo_execution.py` matches the venue UI.
