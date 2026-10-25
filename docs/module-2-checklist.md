# Module 2 checklist: requirement -> file -> test

Evidence run (2026-10-19, Windows 11, Python 3.12, Postgres 16 + Redis 7 via Docker):
`uv run python scripts/dev.py ci` = ruff + format, mypy (84 files), import-linter (5 contracts kept),
**659 tests passed**, combined branch coverage **97.8%** (floor 95%). Docker compose (api + worker + Postgres/RLS + Redis)
brought up healthy; a real credential was created, an unsigned webhook got 401, three identical signed alerts
produced one trigger (`accepted`, then `deduplicated` x2, `duplicate_count=2`) that the embedded dispatcher moved to
`judged`; `scripts/live_smoke_bybit.py` produced a clean snapshot from the real Bybit public API.

Part A - data layer (`backend/app/data`)

| FR | Implementation | Proof |
|---|---|---|
| M1-01 providers + `instrument_spec` | `providers/{fake,bybit,dhan,mt5,yfinance,registry,base}.py` | `test_data_providers.py`, `test_data_providers_dhan.py`, `test_data_providers_mt5_yf.py` (protocol conformance, specs, registry fail-closed) |
| M1-02 symbol normalisation | `core/instruments.py` (`normalize`, aliases, broker suffixes) | `test_instrument_normalize.py` (17 spellings, 6 fail-closed cases, idempotence) |
| M1-03 snapshot builder + prompt block | `snapshot.py`, `indicators.py`, `prompt.py` | `test_data_snapshot.py` (golden prompt block, hand-calculated indicators in `test_data_indicators.py`, hypothesis invariants) |
| M1-04 provenance | `Indicator.provenance`, `MarketSnapshot.provenance`, `degraded_reasons` | `test_data_snapshot.py::test_happy_path_snapshot` |
| M1-05 news | `news.py` (Finnhub header auth / RSS + defusedxml), dedupe, max age, cap | `test_data_news.py` (dedupe, point-in-time, partial/total failure, entity bomb, stale-served) |
| M1-06 sentiment | `sentiment.py` (negation-aware lexicon, `SentimentScorer` hook for an SLM) | `test_data_news.py::test_lexicon_scores`, `::test_score_many_and_aggregate` |
| M1-07 calendar + blackout | `calendar.py`, `health.py` | `test_data_calendar_health.py` (boundaries, feed down fails OPEN with note, data health fails CLOSED) |
| M1-08 chart context | `chart.py` (MCP bridge, null bridge) | `test_data_chart.py` (every failure degrades, hostile labels dropped, size/mime/base64 checks) |
| M1-09 cache / stale-on-error / backoff / breaker | `resilience.py`, `http.py` | `test_data_resilience.py::test_network_cut_second_call_returns_cached_flagged_stale` (PRD acceptance), `test_data_providers.py::test_bybit_network_cut_serves_stale_cache_and_flags_it` |
| M1-10 market hours | `market_hours.py`, `data/holidays_nse.yaml` | `test_data_market_hours.py` (NSE boundaries, DST-correct forex week, missing holiday year fails closed) |
| M1-11 untrusted text | `sanitizer.py` | `test_data_sanitizer.py` (72-case corpus incl. homoglyph/zero-width/multilingual, 500 fuzz cases, PRD headline) |
| M1-12 data quality | `quality.py` | `test_data_snapshot.py` (gaps incl. weekend exemption, stale bars/ticks, crossed book, outliers) |
| M9-03 point-in-time (prepared) | `as_of` on all providers, `PitGuardedProvider`, `LookAheadError` | `test_data_providers.py::test_pit_guard_catches_a_leaking_provider`, `::test_fake_history_is_prefix_stable_across_as_of` |

Part B - trigger engine (`backend/app/triggers`, `app/platform`, `app/api/triggers.py`)

| FR | Implementation | Proof |
|---|---|---|
| M2-01 sources | `normalize.py`, `scheduler.py`, `chart_poller.py` | `test_triggers_normalize.py`, `test_triggers_scheduler_poller.py` (manual, TradingView, generic, MQL5, cron, session-open, rule) |
| M2-02 webhook auth, rate limit, ack | `auth.py`, `ratelimit.py`, `credentials.py`, `api/triggers.py` | `test_triggers_auth_ratelimit.py`, `test_api_triggers.py` (forged/expired/replayed/oversize/cross-tenant, **100-webhook flood** with scope/limit/retry_after, **p95 ack < 500 ms**) |
| M2-03 normalised event | `NormalizedSignal` -> `TriggerEvent` | `test_triggers_normalize.py` |
| M2-04 dedupe | `ingest.py` + `unique(tenant_id, dedupe_key)` | `test_triggers_pipeline.py::test_thirty_polls_of_the_same_bar_create_exactly_one_event` (PRD acceptance), `::test_concurrent_identical_arrivals_race_safely` |
| M2-05 budgets, never silent | `budget.py`, `ingest.py`, `dispatcher.py::release_due`, runtime release loop | `test_triggers_pipeline.py` (queue with visible reason, release on window roll, bypass flagged rules_only, LLM spend with unpriced calls), `test_triggers_infra.py::test_runtime_release_loop_frees_budget_queued_triggers_without_manual_calls` |
| M2-06 single-flight | `singleflight.py`, `dispatcher.py` | `test_triggers_pipeline.py` (queue, coalesce, wait timeout, other instrument not blocked) |
| M2-07 modes, shadow never executes | `ExecutionGate`, dispatcher re-check, import contract | `test_triggers_pipeline.py::test_shadow_mode_never_reaches_execution_even_if_the_processor_tries`, `::test_dispatcher_blocks_a_shadow_execution_claim_even_without_the_executor_gate`; `pyproject` contract "trigger engine cannot reach brokers or the executor" |
| M2-08 chart polling | `chart_poller.py` | `test_triggers_scheduler_poller.py` (edge-triggered cross, dedupe on one bar, missing data never fires, disabled by default) |
| M2-09 inbox, status machine, SSE | `store.py`, `bus.py`, `api/triggers.py` | `test_triggers_pipeline.py::test_transition_matrix_is_enforced` (64 pairs), `test_api_triggers.py` (paging/filters, SSE live + `Last-Event-ID` resume over a real socket), `test_triggers_infra.py` (Redis pub/sub on real Redis) |
| Tenant isolation of the above | RLS on `trigger_status_history`, `webhook_credential` | `test_api_triggers.py::test_tenant_isolation_over_the_api`; `test_db_postgres.py` (RLS + append-only for the new tables) |
| Offline operation (DoD) | `FakeProvider`, `StaticNewsProvider`, `StaticCalendar`, fakes | `test_api_triggers.py::test_whole_path_runs_offline_with_sockets_disabled` |

Docs (DoD): `docs/data-contracts.md`, `docs/webhooks.md`, `docs/trigger-flow.md`, ADR 0005, ADR 0006.

## Coverage notes
Remaining uncovered lines are defensive arms (Redis-bus malformed message, the Windows-only MT5 import path,
Yahoo error paths, a few HTTP error branches). They are listed by `--cov-report=term-missing`.
