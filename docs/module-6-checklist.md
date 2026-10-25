# Module 6 checklist: requirement -> file -> test

Scope: FR-M5-01..07, FR-M8-01..10, FR-M9-01..08. Everything here runs offline; nothing in Module 6 talks to a broker or model API.
**Not live-verified:** nothing new talks to a live service. The `Mt5Fee`/`BybitFee`/`DhanFee` rates are *typical retail defaults*, not
your contract - verify them (`RATES_NOTE`). The MQL5 sample in `webhooks.md` was not compiled in this environment.

## Part A - deterministic rules, baseline (`backend/app/rules`, `backend/app/pipeline/baseline.py`)
| FR | Implementation | Proof |
|---|---|---|
| M5-01 Pine/TradingView alerts | Module 2 webhook (`docs/webhooks.md`), `rule`/`webhook` share `NormalizedSignal` | `test_triggers_*`, `test_api_triggers.py` |
| M5-02 EA path (MT5 `WebRequest`) | HMAC mode + payload vocabulary + MQL5 sample in `docs/webhooks.md` | `test_triggers_auth_ratelimit.py` (HMAC, replay protection) |
| M5-03 sandboxed Python rules, `evaluate(snapshot)`, on bar close | `rules/sandbox.py`, `rule_worker.py`, `repository.py` (immutable versions), `runner.py` (once per bar), examples | `test_rules_sandbox.py` (42 + 1 POSIX-only skip), `test_rules_runner.py` (20) |
| M5-04 baseline = the rules-only trade through the same risk engine | `pipeline/baseline.py` (`simulate_baseline`, `walk_forward`, `BaselineResolver`), written by the journal for **every** directional trigger | `test_rules_runner.py` (baseline for every directional trigger, even when the AI declines; vetoed baseline keeps its reasons; walk-forward conventions; resolver; fees), `test_pipeline_memory.py::test_a_run_stores_...`, `::test_a_signal_the_ai_declined_still_gets_a_baseline...` |
| M5-05 no network / no filesystem / CPU+time limits | 7 layers, see `docs/rules-sandbox.md` | `test_rules_sandbox.py` (socket, file, import, env, fork, CPU loop, memory, output flood; worker defences tested without static validation) |
| M5-06 rules backtestable with the same engine | `rule_signals(...)` trigger source for the replay engine | `test_backtest_replay.py` (replay uses the unchanged dispatcher/pipeline; `rule_signals` is the rule trigger source - exercised through `RuleRunner` in `test_rules_runner.py`) |
| M5-07 no-code rule builder (P2) | `rules/builder.py` (`RuleSpec`, `build_rule`) | `test_rules_sandbox.py::test_a_cross_built_without_code...`, `::test_threshold_and_time_filters_compose`, `::test_the_builder_refuses_nonsense...` |

## Part B - memory, analytics (`backend/app/memory`, `backend/app/api/analytics.py`)
| FR | Implementation | Proof |
|---|---|---|
| M8-01 decision journal with complete reason chains (target >= 95%) | `pipeline/journal.py`, `memory/journal_check.py` (+ `GET .../journal-health`) | `test_memory.py::test_pipeline_decisions_have_complete_reason_chains` (5/5 incl. degraded paths), `::test_missing_evidence_is_reported_per_decision` |
| M8-02 outcome sync from venue history | `memory/outcome_sync.py` | `test_outcome_sync.py` (5): platform-closed position gets exactly one outcome; no history / venue forgot / lookup raises / no risk amount are counted, not invented |
| M8-03 trade-memory recall (summaries by id; semantic recall) | `memory/features.py`, `recall.py` (`TradeMemory`, `HashingEmbedder`, `sync_outcomes`) | `test_memory.py` (recall order, open trades never recalled, outcomes copied incl. skipped), `test_pipeline_memory.py::test_resolved_outcomes_are_recalled...` |
| M8-04 calibration, `calibrated` gate for auto mode | `memory/calibration.py`, table `calibration_snapshot`, `CalibrationService` is the `CalibrationSource` | `test_memory.py` (well/over-calibrated, too few, constant confidence, service + audit), `test_pipeline_memory.py::test_the_real_calibration_service_decides...` |
| M8-05 A/B incl. trades the AI skipped | `memory/analytics.py` (`ab_report`, `SkippedAnalysis`) | `test_memory.py::test_ab_says_when_the_ai_helped...`, API test |
| M8-06 weekly review (code-measured; model only drafts a proposal) | `memory/review.py`, table `weekly_review` | `test_memory_review.py` (13): SL-hunting 1/7, target-achievement 18/7, overtrading/revenge/off-session; proposal created and **not applied**; bad drafts discarded |
| M8-07 metrics catalog and groupings | `memory/metrics.py` | `test_memory.py` (hand-calculated expectancy/PF/drawdown, edge cases, groupings) |
| M8-08 LLM cost per signal / trade / R | `AnalyticsService.costs` | API test |
| M8-09 export CSV/Parquet; deletable journal | `analytics.export_rows/to_csv/to_parquet` (formula-injection guard) | `test_memory.py::test_export_neutralises_spreadsheet_formulas...`; **erase: Module 8** (append-only journal needs a privileged path) |
| M8-10 memory hygiene | summaries from enumerated tokens only | `test_memory.py::test_features_are_enumerated_tokens_only` |
| Module DoD: 50 closed trades -> calibration curve + A/B + metrics via API | `api/analytics.py` | `test_memory.py::test_fifty_synthetic_trades_produce_metrics_calibration_ab_equity_and_costs_through_the_api` |

## Part C - replay, backtest, paper, promotion (`backend/app/backtest`)
| FR | Implementation | Proof |
|---|---|---|
| M9-01 replay through the same code path | `backtest/replay.py` (`ReplayEngine`, `ReplayFeed`, `recorded_signals`, `rule_signals`) | `test_backtest_replay.py`: stops/targets fire inside bars; baselines resolve on the same bars; costs included |
| M9-02 LLM cache keyed by (prompt hash, model), "cached judgment" | `backtest/cache.py`, `LLMResponse.cached`, `RunStats`, orchestrator label | `::test_a_week_replays_identically_twice_when_the_cache_is_on` (identical fingerprint, **0 model calls**, every decision labelled), `::test_without_the_cache_...` (control), `::test_the_cache_key_covers...` |
| M9-03 look-ahead guard + deliberately leaking provider | `ClockGuardedProvider` over `PitGuardedProvider` | `::test_a_leaking_provider_is_caught_by_the_guard`, `::test_a_replay_on_a_leaking_provider_cannot_produce_a_trade` |
| M9-04 per-venue costs (MT5 commission, Bybit fees + funding, Dhan brokerage/STT/GST/...) | `backtest/costs.py`, `PaperBroker(fee_fn=)`, `baseline_fee_fn` | `test_backtest_costs.py` (12, hand-calculated incl. Dhan 40.1565 / 95.1565) |
| M9-05 walk-forward / OOS / overfit warning (P2, basic) | `backtest/walkforward.py` | `test_backtest_promotion.py` (windows tile, split, 5 warning reasons) |
| M9-06 paper trading + per-strategy equity curve | paper broker through the live pipeline; `GET .../equity` | `test_memory.py` (API), pipeline tests on `PaperBroker` |
| M9-07 promotion enforced in code | `backtest/promotion.py` (`StrategyLifecycle`, `PromotionPolicy`), pipeline passes `live_authorized` | `test_backtest_promotion.py` (15): unqualified refused with reasons, each criterion alone blocks, only a person + acknowledgement, safer moves free, paper strategy cannot reach a LIVE account |
| M9-08 caveat banner text | `LLM_BACKTEST_CAVEAT`, `RATES_NOTE`, `GET .../caveats`, in every `ReplayReport` | `test_memory.py` (API), replay report |

## Gaps found and closed while building
* `ClosedTrade.fees` in the paper broker carried only the closing fee, so R-multiples ignored the entry commission. It now carries the
  closing fee plus the closed quantity's share of the opening fees.
* The orchestrator never told the executor whether a strategy was LIVE (`live_authorized` was always false). It now reads
  `strategy.state`; only `StrategyLifecycle.transition` can make a strategy live.
* "Automation vs person" was duplicated in the skill proposal service; it is one helper now (`platform/actors.py`).
* The journal's completeness check treated an AI-unavailable fallback (all analysts down / context too large) as missing evidence.
* `risk_decision` rows for declined signals are intentionally absent; the baseline row is what makes skipped trades measurable.

## Deferred / honest limits
* **Journal erasure** (FR-M8-09 "user-deletable") -> Module 8 (privacy export/erase) because `decision` and friends are append-only.
* **pgvector** column/index for recall (FR-M8-03 P1): recall currently scores the latest 500 resolved summaries in Python. Fine for a
  single trader; switch to pgvector (same `MemoryRecall` interface) before SaaS scale.
* The sandbox is process-level (see `rules-sandbox.md`); OS-level isolation is required before accepting rules from strangers.
* The intraday square-off supervisor is not stepped by the replay engine (pass `after_bar=` to run it); multi-instrument strategies
  are not supported (a strategy trades one instrument in v1).
* `CalibrationService` is ready to be the risk-input `CalibrationSource`; the production composition root that wires it (and the
  `BaselineResolver`, `OutcomeSync`, `WeeklyReviewService` schedules) is **Module 7** (supervisors and scheduled jobs).
* Replay and baseline fills use bar data only (no order book); slippage is `slippage_ticks` + `spread_ticks`.
