# Module 4 checklist: requirement -> file -> test

Evidence run (2026-10-24, Windows 11, Python 3.12, Postgres 16.2 + pgvector via `pgserver`, no Docker): see the numbers at
the bottom. `app/execution` has **100% branch coverage** (`dev.py exec-cov`, part of `dev.py ci`); two new import
contracts are kept ("brokers are plug-ins", "the last gate has no LLM and no web layer"). **Not live-verified:** Bybit
order endpoints, Dhan, MT5 - they are tested against stateful fakes of the documented APIs (see `docs/brokers.md`).

| FR | Implementation | Proof |
|---|---|---|
| M7-01 Broker protocol, typed errors, human messages | `core/interfaces.py::Broker`, `brokers/errors.py` (`human_message`), `brokers/base.py` | `test_broker_conformance.py` (24 behaviours x Paper/Bybit/Dhan/MT5) |
| M7-13 / M9-06 Paper broker (reference) | `brokers/paper.py` (spread, slippage, fees, partials, SL/TP, gap fills, margin, faults) | `test_broker_paper.py` (19), conformance |
| M7-02 MT5 adapter (magic tagging, lots/ticks, Windows import guard) | `brokers/mt5.py` | `test_broker_mt5.py` + conformance against `tests/venues/mt5_venue.py` |
| M7-02 Dhan adapter (super orders, correlation id, MIS/INTRADAY, lots->units, sandbox env) | `brokers/dhan.py` | `test_broker_dhan.py` + conformance against `tests/venues/dhan_venue.py` |
| M7-02 Bybit adapter (signed v5, orderLinkId, one-way, testnet/demo) | `brokers/bybit.py` | `test_broker_bybit.py` (signature verified by the fake exchange) + conformance against `tests/venues/bybit_venue.py` |
| M7-02 environment badge enforcement | env derived from URL / trade mode; `Executor._live_checks` | `test_broker_bybit.py::test_the_base_url_decides...`, `test_broker_mt5.py::test_the_terminal_account_type...`, `test_execution_executor.py` (env/identity mismatch blocks) |
| M7-03 only the executor calls order methods | `execution/executor.py` | `test_execution_executor.py::test_only_the_executor_calls_broker_order_methods` (source grep), import contracts |
| M7-04 idempotency, deterministic ids | `core/tags.py::venue_client_id`, `order_intent.idempotency_key` unique | `test_execution_executor.py::test_the_same_decision_never_produces_a_second_order`, conformance `test_sending_the_same_intent_twice...` |
| M7-04 unknown outcome => reconcile, never re-send (PRD acceptance) | `Executor._resolve_unknown`, `reconcile_order` | `test_execution_executor.py::test_network_drop_mid_order_resolves_by_lookup_and_never_duplicates` (PRD acceptance), `::test_unknown_outcome_with_a_failing_lookup_stays_pending...`, `::test_a_hanging_broker_times_out...`, conformance `test_a_lost_answer_is_an_unknown_outcome...`, `test_execution_gaps.py` |
| M7-05 pre-flight (shadow gate, risk approval, confirmation, LIVE authorisation, kill switch, identity, env, health, stale quote, price drift) | `Executor._static_checks`, `_live_checks` | `test_execution_executor.py` (one test per gate), `test_execution_gaps.py` |
| M7-06 tagging; kill switch touches only system positions, < 10 s | `core/tags.py`, `Broker.close_tagged`, `Executor.emergency_close` | conformance `test_the_kill_switch_closes_only_system_tagged_positions`, `test_execution_executor.py::test_kill_switch_closes_only_system_tagged_positions_within_ten_seconds`, `phase0_demo` step 6 |
| M7-07 lifecycle persisted, append-only | `execution/lifecycle.py`, `store.py`, `order_event` | `test_execution_executor.py::test_order_transition_matrix`, `test_execution_postgres.py::test_order_history_is_append_only...` |
| M7-08 reconciler, drift within 60 s | `execution/reconciler.py`, `supervisor.py` | `test_execution_reconciler.py` (12 drift cases), `test_execution_supervisor.py::test_injected_drift_is_alerted_within_sixty_seconds...` |
| M7-09 trade profiles: square-off, max hold, Dhan MIS mandatory | `execution/squareoff.py` + `risk/profiles.py` | `test_execution_squareoff.py` (25) |
| M7-10 position management: partial +1R, break-even, ATR trail, stops only tighten | `execution/position_manager.py` | `test_execution_position_manager.py` (hypothesis invariants, runner through the executor) |
| M7-11 human error messages | `brokers/errors.py::HUMAN` | `test_broker_*` rejection mappings |
| M7-12 credentials: vault at call time, trade-only verification, attestation | `brokers/base.py` (`VaultCredentials`), `brokers/linking.py`, adapters' `verify_credentials` | `test_broker_linking.py`, `test_broker_bybit.py` (withdraw/read-only refused, revocation immediate) |
| M7-14 MT5 for SaaS (design only) | `docs/mt5-saas-design.md` | n/a |
| Outcome sync (R-multiple, MAE/MFE, fees) | `execution/outcomes.py`, adapters' `close_info` | `test_execution_reconciler.py` (loss/win/idempotent/missing risk refused) |
| Multi-tenant + RLS on the execution tables | migration `0004`, `PositionRecord`, `KillSwitchRow` | `test_db_postgres.py::test_rls_enabled_and_forced_on_every_tenant_table`, `test_execution_postgres.py` |
| DoD demo | `scripts/phase0_demo_execution.py` (risk -> executor -> management -> reconcile -> kill switch, then the same intent on every adapter) | run by hand; exits non-zero on any failed safety check |

## Gaps found while building Module 4 (and closed)
* The reconciler matched internal records only against *tagged* venue positions, so a venue that drops tags (Dhan CNC
  overnight) would have looked like "position closed". Records now match on position id regardless of tag.
* `venue_client_id` could not carry the strategy on venues without per-position tags; it now embeds the strategy prefix
  (Bybit/Dhan) and the reconciler resolves strategies from either tag form (`tag_matches_strategy`).
* `HistorySource.close_info` gained `since` so a re-opened Bybit symbol cannot pick up an older position's P&L.
* JSON `mgmt_state` stored a scale-12 Decimal string on Postgres (`1991.750000000000`); normalised.
* The unreachable "still UNKNOWN" branch in the reconciler was replaced by an informational mismatch.

## Known limits (deliberate, documented)
* Dhan: reducing a position does not resize the remaining super-order legs (the venue keeps the original leg quantity).
* Bybit: one-way position mode only; hedge mode is rejected by design (position id = symbol).
* A single stop/target per position; ladders and OCO groups are Module 8 / later.

## Evidence (2026-10-24)
`uv run python scripts/dev.py ci` with Postgres 16.2 + pgvector (`TEST_DATABASE_URL`), no Redis: ruff + format clean, mypy
115 files clean, import-linter **7 contracts kept**, **1155 passed / 7 skipped (Redis)**, combined branch coverage **97.19%**
(floor 95%), `app/risk` **100%**, `app/execution` **100%**. `scripts/phase0_demo_execution.py` passes all safety checks.
