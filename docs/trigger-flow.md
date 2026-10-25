# Trigger flow (FR-M2-04..09)

```mermaid
flowchart TD
    SRC["Sources: webhook / manual / cron / session-open / rule (chart poll)"] --> NORM["normalize -> NormalizedSignal<br/>symbol via instrument master, bar_time floored"]
    NORM --> IGN{"exit action?"}
    IGN -- yes --> ACK1["200 ignored (nothing stored)"]
    IGN -- no --> STRAT{"strategy exists<br/>+ instrument/timeframe match?"}
    STRAT -- no --> REJ["422 rejected with reason"]
    STRAT -- yes --> DUP{"dedupe key seen?<br/>(strategy, instrument, direction, bar_time)"}
    DUP -- yes --> BUMP["duplicate_count += 1<br/>200 deduplicated (original id)"]
    DUP -- no --> INS["INSERT trigger_event (status received)"]
    INS --> GATE{"strategy paper/live?<br/>market open?"}
    GATE -- no --> BLK["blocked + reason"]
    GATE -- yes --> BUD{"within budget?"}
    BUD -- no, queue --> Q["queued (release_at stored)"]
    BUD -- no, bypass --> BYP["mode_override = rules_only (flagged)"]
    BUD -- yes --> ENQ["enqueue job"]
    BYP --> ENQ
    ENQ --> SF{"single-flight lease<br/>(tenant, instrument)"}
    SF -- held by another --> WAIT["queued: waiting for in-flight run<br/>(coalesce keeps newest only)"]
    SF -- acquired --> PROC["processing"]
    PROC --> PRC["TriggerProcessor (Module 5)"]
    PRC --> J["judged"]
    PRC --> BL2["blocked (error/timeout/forbidden)"]
    J --> EX{"ExecutionGate:<br/>mode != shadow"}
    EX -- allowed --> X["executed"]
    EX -- shadow --> BL2
```

## Statuses

`received -> queued | processing | deduped | blocked`, `queued -> processing | deduped | blocked`,
`processing -> judged | blocked`, `judged -> executed | blocked`. `deduped`, `blocked`, `executed` are terminal.
Every transition appends an immutable row to `trigger_status_history` (with the user-visible reason), is
published on the event bus **after commit**, and is available over SSE (`GET /api/v1/triggers/stream`).

## Guarantees <!-- claims-ok: technical delivery guarantees, not performance -->

* **Nothing is dropped silently.** Over budget -> `queued` (with when it clears) or `bypass` (runs as
  `rules_only`, flagged); rate limited -> HTTP 429 with the reason; every other refusal is a stored `blocked`
  trigger or an explicit 4xx.
* **Duplicates are free.** The DB unique constraint on `(tenant_id, dedupe_key)` is the source of truth; a KV
  marker only avoids repeated round trips. 30 polls of one bar -> one event, `duplicate_count = 29`.
* **One run per instrument.** A Redis/in-memory lease (`sf:{tenant}:{instrument}`) with heartbeat; a crashed
  holder frees itself when the lease expires; waits longer than `max_wait_seconds` end as `blocked`.
* **Shadow never trades.** `ExecutionGate.check` is the single rule; the dispatcher enforces it again even if a
  processor claims it executed; `app.triggers` is import-linted against `app.execution`/`app.brokers`.
* **At-least-once, idempotent.** The row is committed before the job is enqueued; redelivery of a finished
  trigger is a no-op; `Dispatcher.recover` re-enqueues unfinished rows after a restart and **blocks** anything
  that was mid-processing (never silently re-run: a re-run could execute twice).

## Operating the budgets

Per strategy `config` JSON (all optional): `{"budget": {"max_triggers_per_hour": 30, "max_llm_usd_per_day": "5.00",
"on_exceed": "queue"|"bypass"}, "single_flight": "queue"|"coalesce", "process_when_market_closed": false}`.
Tenant defaults come from `HNYZON_TRIGGER_DEFAULT_MAX_PER_HOUR` and `HNYZON_LLM_DEFAULT_MAX_USD_PER_DAY`.
LLM calls with an unknown price are counted separately (`unpriced_calls`) and never treated as free.
Budget-queued triggers are released by `Dispatcher.release_due` (call it from a periodic job).
