# Module 3 checklist: requirement -> file -> test

Evidence: `app/risk` has **100% branch coverage** from its own tests (`dev.py risk-cov`), **13/13 mutations killed**
(`dev.py mutation`: a flipped comparison in each key rule fails a test), import contract "risk engine is pure" kept.
The per-rule table (inputs, outcome, test id) is generated into `docs/risk-rules.md` (`app/risk/docs.py`).

| FR | Implementation | Proof |
|---|---|---|
| M6-01 sizing, round DOWN, per-venue | `risk/sizing.py` (`loss_per_unit`, `raw_size`, `quantize_size`), `engine.py` | `test_risk_sizing.py` (hypothesis: never above risk %, monotonic in equity, never negative, rounds down; golden cases MT5/Dhan/Bybit) |
| M6-02 SL/TP per profile, LLM levels advisory only | `risk/levels.py`, `profiles.py` | `test_risk_levels.py` (ATR bounds, min R:R, clamped/ignored hints recorded) |
| M6-03/04 limits, 2% hard cap, daily/weekly/drawdown | `risk/limits.py`, `rules.py` | `test_risk_engine.py` (cap not overridable, each loss limit at the exact boundary) |
| M6-05 exposure caps, correlation groups | `rules.py` | `test_risk_engine.py` |
| M6-06 vetoes (opposite position, stop vs spread, session, whitelist) | `rules.py` (23 veto rules, fixed order, all evaluated) | `test_risk_engine.py` (reason list complete and ordered) |
| M6-07 reductions without compounding | `rules.py::reduction_triggers`, `engine.py` | `test_risk_engine.py` (precedence, below-minimum => veto) |
| M6-08 news blackout (auto) | `rules.py` | `test_risk_engine.py` |
| M6-09 confidence gate | `engine.py::_confidence_gate` | `test_risk_engine.py` (auto needs confidence >= floor AND calibrated; rules-only needs the flag) |
| M6-10 fail closed on missing inputs | `rules.py::missing_inputs` | `test_risk_engine.py` (table-driven: every input absent) |
| M6-11 leverage / liquidation guard | `rules.py`, `sizing.py` | `test_risk_india_crypto.py` |
| M6-12 India: MIS/CNC/NRML, lots, margin, circuits, naked options | `rules.py` | `test_risk_india_crypto.py` |
| M6-13 kill-switch decision logic + order-rate circuit breaker | `risk/killswitch.py`; store `execution/killswitch_store.py` | `test_risk_killswitch_policy.py`; execution half in `test_execution_executor.py` (< 10 s drill) |
| M6-14 limit-change policy, cooling-off, audit | `risk/limits_policy.py`, `platform/risk_limits.py` (migration `0003`) | `test_risk_killswitch_policy.py`, `test_platform_risk_limits.py` |
| M6-15 ruleset version, determinism, golden files | `RULESET_VERSION`, `engine.assess` | `test_risk_engine.py` (1000 randomised inputs twice => identical; package-purity scan) |
| CLI | `python -m app.risk.explain <fixture.json>` | `test_risk_killswitch_policy.py::test_explain_cli_prints_the_reason_chain`, `::test_explain_cli_error_paths`; `::test_every_catalogued_rule_points_at_a_real_test` keeps `risk-rules.md` honest |
