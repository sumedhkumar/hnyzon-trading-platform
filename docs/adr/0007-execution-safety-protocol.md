# ADR 0007: Execution safety protocol (single path, unknown outcomes, attribution)

Status: accepted (Module 4)

## Context
Orders are the only irreversible thing the platform does. Three failure classes cause most real-world trading incidents:
duplicate orders (retry after a lost answer), orders the system does not know it has (or the reverse), and the system
touching positions it does not own (the user's manual trades).

## Decisions
1. **One order path.** `Executor` is the only caller of `place_order`, `cancel`, `modify_stops`, `reduce_position`,
   `close_position`, `close_tagged`. A test greps the source tree and asserts exactly one call site per method;
   import-linter forbids `app.execution` from importing the LLM/agent layer and forbids `app.brokers` from importing the
   executor. `SquareOffService`, `PositionManager` and the reconciler's order adoption all go *through* the executor.
2. **Idempotency by construction.** `idempotency_key = dec-<decision hex>`; `order_intent` has a unique key. The venue
   client id is a deterministic hash of that key (`venue_client_id`), so a lost answer is resolved by *looking the order
   up*, never by sending again. Adapters whose venue does not enforce uniqueness (Dhan correlationId, MT5 comment) look the
   id up before every placement.
3. **Three failure classes, one meaning each.** `BrokerUnavailable` = provably never sent; `BrokerRejected` = the venue said
   no; `UnknownOutcome` (and any other exception after the request left) = unknown, recorded as `unknown`, resolved only by
   lookup. An order leaves `unknown` only through a lookup answer; a negative answer from a *working* lookup is the only
   proof that nothing was placed.
4. **Append-only history.** `order_event` rows are never updated; `orders` is the immutable header. The lifecycle is a
   validated state machine (`created -> sent -> acked -> partial -> filled | rejected | cancelled | unknown`).
5. **Attribution without custody of the book.** Every order carries the strategy: MT5 via the `magic` number, Bybit via
   `orderLinkId = hz-<strategy8>-<hash>`, Dhan via `correlationId = hz<strategy8><hash>`. Positions are attributed through
   the order that opened them. Only system-tagged positions are closed by the kill switch or reconciled as ours; an
   untagged position is *never* touched. A `known_positions` hook keeps attribution when a venue drops order history.
6. **The reconciler is read-only.** It compares venue and database, adopts unknown orders *via the executor*, closes
   records for positions that left the venue (writing an Outcome when evidence exists), alerts on drift, and can pause a
   strategy. Internal records match venue positions by id regardless of tag, so a lost tag can never look like a close.
7. **Exits live at the venue.** Entries always carry SL/TP at the exchange (Bybit `tpslMode=Full`, Dhan super order legs,
   MT5 `sl`/`tp`), so a platform outage cannot leave a position unprotected.
8. **Environment is read from the account, not trusted from config.** The adapter reports the real environment
   (Bybit base URL, MT5 trade mode, Dhan endpoint); pre-flight blocks on a mismatch with the linked handle, and LIVE needs
   the global flag, the tenant flag, the strategy promotion and an explicit link acknowledgement.

## Consequences
* A few extra read calls per order (lookup-before-place, post-fill poll). Accepted: an order costs milliseconds, a
  duplicate costs money.
* Dhan positions older than a day lose their opening order in the venue's book; the `known_positions` hook (fed from
  `position_record`) is what keeps them system-owned.
* `UnknownOutcome` can leave an order pending when the lookup API is also down; the reconciler keeps retrying and alerts,
  and a human can resolve it - we never guess.
