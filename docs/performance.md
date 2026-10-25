# Performance: the PRD budgets, measured

PRD section 6: **webhook ack < 500 ms; rules_only < 2 s; trigger -> verdict p95 < 45 s for ai_filter; 50 triggers/min aggregate** (Phase 2 target). Measured with
`uv run python scripts/loadtest.py` (also `uv run python scripts/dev.py loadtest`); `scripts/dev.py release-gate` runs it.

## Result (2026-10-24, Windows 11 laptop, Python 3.12, SQLite file, one process)

| Measurement | n | p50 | p95 | p99 | max | Budget | |
|---|---|---|---|---|---|---|---|
| Webhook acknowledgement | 200 | 24 ms | **47 ms** | 74 ms | 163 ms | p95 < 500 ms | pass |
| rules_only trigger -> stored verdict | 40 | 0.2 s | **0.2 s** | 0.2 s | 0.2 s | p95 < 2 s | pass |
| ai_filter trigger -> stored verdict (modelled model latency) | 40 | 6.2 s | **7.3 s** | 7.7 s | 7.7 s | p95 < 45 s | pass |
| Sustained 50 triggers/min, arrival -> verdict (30 s, open loop) | 25 | 6.5 s | **7.3 s** | 7.7 s | 7.7 s | p95 < 45 s; none stuck or dropped | pass |

The modelled model latency is 1.5 s for the fast tier (the four analysts run in parallel) and 4.0 s for the deep tier (the judge), each jittered by +/- 30 %, so the
unavoidable floor is about 5.5 s; the application's own overhead (data snapshot, context pack, journal writes, risk engine) is therefore roughly **0.7 s per decision**.

## What this does and does not show

* It is the **real composition root** (webhook auth and rate limit, dedupe, budgets, single-flight, data snapshot, analysts, judge, risk engine, journal, notifications) run over ASGI in one process.
* It **excludes** network and TLS, a real model's latency distribution and tail (a model that takes 60 s once will take 60 s: the per-call timeout and the `skip`/`rules_only` fallback then apply),
  the real brokers, a Redis queue, and multi-process or multi-host scaling. It bounds the application's own cost; it is not a capacity plan.
* The latency model is an assumption, printed with every report. Change it with `--scale` (for example `--scale 4` to see what happens when the model is four times slower).
* Webhook intake is deliberately rate limited (60 per tenant per minute and a per-IP limit by default); the load test lifts those limits to measure the handler itself.
* Single-flight is per instrument: two signals on the same instrument are never judged at once, the second waits (shown as `queued` with the reason). The sustained run spreads signals across instruments, as a real
  account does; one instrument receiving more than ~8 signals a minute will queue behind a 7 s decision, by design.

## Tuning

| Symptom | Knob |
|---|---|
| Decisions queue behind each other | Fewer, slower signals per instrument; shorter bar timeframes multiply signals - widen the timeframe or use `coalesce` (`single_flight`) |
| Database pool exhausted under many dashboards | `HNYZON_DB_POOL_SIZE`, `HNYZON_DB_MAX_OVERFLOW`; one request never holds two sessions (regression test) |
| Model latency or cost too high | Point the fast tier at a smaller model; narrow the analyst roster (`agents.roster`); lower `context_token_budget`; set a stricter `max_llm_usd_per_day` so spend queues or bypasses to rules-only |
| Webhook bursts rejected | Raise `HNYZON_WEBHOOK_RATE_LIMIT_PER_MINUTE` (and the per-IP one) deliberately; the 429 says which limit and when to retry |
| Several API processes | Needs Redis for rate limits, dedupe and the queue (`HNYZON_REDIS_URL`); the embedded dispatcher assumes one process |
| SQLite write contention | Move to Postgres (compose bundle); the SQLite edition is single-owner |

## Reproducing

```
uv run python scripts/loadtest.py                       # realistic latencies, about 3 minutes
uv run python scripts/loadtest.py --scale 0.05 --seconds 10 --ai 10   # a quick smoke run
uv run python scripts/loadtest.py --json load.json      # machine-readable report
```
The exit status is non-zero if any budget is missed. A miniature run is part of the test suite (`test_release_checks.py`).
