# MT5 in a multi-tenant SaaS (FR-M7-14) - design only, nothing built

## The constraint
The official `MetaTrader5` Python package talks to a **Windows desktop terminal** over local IPC. One terminal process holds
one logged-in account at a time, is not thread-safe, and needs a GUI session. A SaaS therefore cannot "just call MT5" from
a Linux API container, and one terminal cannot serve several tenants safely.

`Mt5Broker` (`app/brokers/mt5.py`) already isolates this: it only needs an object with the `MetaTrader5` API surface and
serialises calls on one lock. The three options below differ in **where that object lives**.

## Options

| | A. Per-tenant Windows worker (hosted) | B. Bridge service + pooled terminals | C. Self-hosted worker (user runs it) |
|---|---|---|---|
| Where the terminal runs | our Windows VM/containers, one terminal per tenant account | our Windows pool; a bridge multiplexes N terminals | the user's own PC/VPS |
| Credentials | we hold the MT5 login (investor/trader password) | same as A | **never leave the user** |
| Isolation | strongest (process + OS user per tenant) | weaker (shared host, one bug leaks across tenants) | n/a - the user owns it |
| Cost / ops | highest: Windows licences, RDP-less GUI automation, patching, broker server lists | medium: pooling logic, health, restarts | lowest for us |
| Latency | low (same region as API) | low | depends on the user's link |
| Liability | highest (we custody a login) | highest | lowest |
| Failure modes | terminal crash, broker server change, MT5 update prompts | bridge becomes a SPOF | user PC off/asleep |

## Recommendation
1. **Phase 1-2: option C** for every MT5 user. A small signed worker (`hnyzon-mt5-agent`) runs next to the terminal, opens an
   **outbound** WebSocket/HTTPS long-poll to the platform (no inbound ports), and exposes exactly the `Broker` Protocol
   methods as RPCs. The platform's `Mt5Broker` is constructed with an RPC proxy instead of the in-process module (the class
   already takes `mt5_module`; the proxy implements the same calls). This matches the "no custody, trade-only keys" principle.
2. **Phase 3: option A** as a paid add-on for users who cannot keep a machine online, one isolated Windows container per
   account, credentials in the tenant's vault, never in logs.
3. Option B only if per-tenant Windows hosts become the cost bottleneck and a pooled design passes a security review.

## Contract for the worker (what to build later)
* **Auth:** per-tenant enrolment token -> mTLS client certificate; the platform rejects workers whose certificate subject does
  not match the tenant and account reference.
* **Transport:** request/response RPC with a **request id**; every order-affecting RPC carries the venue client id, so a lost
  response resolves through `order_by_client_id` exactly like any other adapter (no blind retry).
* **Heartbeat:** every 5 s with terminal state (connected, account number mask, trade mode DEMO/REAL, server time offset).
  Missing 3 heartbeats => broker health `ok=False` => executor pre-flight blocks new entries; the reconciler reports
  `broker_unreachable`. **Positions keep their exchange-side SL/TP**, which is why entries always carry stops.
* **Safety on the worker:** it must refuse any order whose `magic` is outside the system range and any `TRADE_ACTION_DEAL`
  that is not part of an intent the platform signed (HMAC over the intent id + fields), so a compromised platform session
  cannot drive arbitrary trades.
* **Version pinning:** worker reports its API contract version; the platform refuses unknown major versions.
* **Offline behaviour:** the worker never queues orders locally. If it is offline the platform sees `BrokerUnavailable`
  (provably not sent).

## Open questions to settle before building
* Broker T&Cs for hosting a client's MT5 login (some forbid third-party hosting).
* Whether investor-password (read-only) logins are enough for the reconciliation-only "advisor" product tier.
* Windows container licensing for option A at scale.
