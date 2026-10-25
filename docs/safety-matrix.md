# Safety matrix: every safety requirement -> the scenario that breaks it -> the test that proves it holds

Every test id below is checked to exist by `backend/tests/test_release_checks.py::test_the_safety_matrix_names_only_tests_that_exist`.
The scenarios marked **S** live in `backend/tests/safety/` and run the *whole application* (real composition root, risk engine, executor and
paper broker over ASGI, a scripted model and synthetic data, no network). The others are the focused unit/integration tests the scenarios build on.
Run just the suite with `uv run pytest backend/tests/safety`.

## Orders only through the risk engine, with parameters from code

| Requirement (PRD) | What is attempted | Test |
|---|---|---|
| Zero orders without passing the risk engine (section 6) | The model is confident but the limits allow nothing (the first-run state) | **S** `backend/tests/safety/test_orders_and_risk.py::test_s01_a_confident_ai_cannot_trade_what_the_risk_limits_do_not_allow` |
| Zero order parameters from an LLM (section 6, principle 1) | The judge replies with its own size, stop, target and leverage | **S** `backend/tests/safety/test_orders_and_risk.py::test_s02_order_parameters_come_from_the_risk_engine_never_from_the_model`; `backend/tests/test_core_models.py` |
| Only the executor calls an adapter's order method (FR-M7-03) | Another module sends an order | `backend/tests/test_architecture.py`; `backend/tests/test_execution_executor.py` |
| Daily loss cap blocks the next trade (FR-M6-04) | The day's realised loss is past the cap | **S** `backend/tests/safety/test_orders_and_risk.py::test_s29_a_spent_daily_loss_cap_blocks_the_next_trade` |
| An unreadable positions feed blocks trading (FR-M6-10) | The broker's positions call fails | **S** `backend/tests/safety/test_orders_and_risk.py::test_s30_when_the_positions_feed_is_unreadable_no_trade_is_taken` |
| Shadow mode never trades (FR-M2-07) | A perfect signal on a shadow strategy | **S** `backend/tests/safety/test_orders_and_risk.py::test_s03_a_shadow_strategy_never_trades_however_good_the_signal` |
| Idempotent orders (section 6) | The same confirmation twice | **S** `backend/tests/safety/test_orders_and_risk.py::test_s04_confirming_twice_places_one_order` |

## Paper before live

| Requirement | What is attempted | Test |
|---|---|---|
| Real money off by default (section 3, FR-M11-08) | Linking a live account while the master switch is off | **S** `backend/tests/safety/test_orders_and_risk.py::test_s05_real_money_is_off_by_default_and_a_live_account_cannot_even_be_linked` |
| A strategy cannot skip paper (FR-M9-07) | draft -> live | **S** `backend/tests/safety/test_orders_and_risk.py::test_s06_a_strategy_cannot_skip_the_paper_stage` |
| Live needs a person, evidence and calibration | Automation promotes; no evidence | `backend/tests/test_backtest_promotion.py` |
| Live needs MFA, accepted documents, a declared country and a cleared region | Going live without each of them | `backend/tests/test_api_security.py::test_going_live_needs_mfa_then_compliance_then_evidence`; `backend/tests/test_backtest_promotion.py::test_promotion_to_live_is_refused_until_compliance_clears_the_venue` |
| The executor re-checks compliance before every live order | A stale promotion after a document version changed | `backend/tests/test_execution_executor.py::test_the_compliance_gate_blocks_live_orders_and_fails_closed_when_unreadable` |
| India live execution off until counsel clears it | A declared Indian jurisdiction | `backend/tests/test_api_security.py::test_india_stays_switched_off_until_the_operator_flag_clears_it` |
| A live-money environment cannot boot without a login | `environment=LIVE`, `auth_mode=none` | **S** `backend/tests/safety/test_injection_isolation_secrets.py::test_s28_a_live_money_environment_cannot_boot_without_a_login` |

## Kill switch (within 10 s) and reconciliation (within 60 s)

| Requirement | What is attempted | Test |
|---|---|---|
| Kill switch completes within 10 s and closes only our positions | Engage with open positions; then a new signal | **S** `backend/tests/safety/test_kill_switch_and_reliability.py::test_s14_the_kill_switch_closes_everything_within_ten_seconds_and_blocks_new_orders` |
| It stays engaged until a person types the release word | Release with the wrong word | **S** `backend/tests/safety/test_kill_switch_and_reliability.py::test_s15_the_kill_switch_stays_engaged_until_a_person_types_the_release_word` |
| Reconciler detects drift (section 6) | A position closed in the broker's own app | **S** `backend/tests/safety/test_kill_switch_and_reliability.py::test_s16_the_reconciler_notices_a_position_closed_behind_our_back` |
| Drift pauses the strategy and alerts the person (not just a log line) | A position reduced in the broker's own app | **S** `backend/tests/safety/test_kill_switch_and_reliability.py::test_s31_quantity_drift_pauses_the_strategy_and_raises_an_alert` |
| It ignores the user's manual trades and flags our orphans | A manual position, then an orphan of ours | **S** `backend/tests/safety/test_kill_switch_and_reliability.py::test_s17_a_manual_position_at_the_venue_is_none_of_our_business_but_an_orphan_of_ours_raises_an_alert` |

## Degraded modes (section 6 "Availability") and chaos

| Failure injected | Required behaviour | Test |
|---|---|---|
| LLM down | Skip (default) and say so | **S** `backend/tests/safety/test_degraded_modes.py::test_s07_when_the_ai_is_down_the_default_is_to_skip_and_say_so` |
| LLM down, strategy set to rules_only | Signal forwarded, flagged, still through the risk engine and a person | **S** `backend/tests/safety/test_degraded_modes.py::test_s07b_with_the_rules_only_setting_the_signal_still_has_to_pass_the_risk_engine_and_a_person` |
| Market data down | Block before any model spend | **S** `backend/tests/safety/test_degraded_modes.py::test_s08_when_market_data_is_down_the_trigger_is_blocked_before_any_model_is_paid` |
| Calendar feed down | Visible, "event risk UNKNOWN, not zero", a person still confirms | **S** `backend/tests/safety/test_degraded_modes.py::test_s09_a_dead_calendar_feed_is_visible_in_the_decision_and_never_means_zero_event_risk` |
| Database failure while recording the order | Nothing is sent to the venue | **S** `backend/tests/safety/test_degraded_modes.py::test_s10_a_database_failure_while_recording_the_order_means_no_order_is_sent` |
| Network drop after the order was sent | Resolved by reconciliation, never re-sent | **S** `backend/tests/safety/test_degraded_modes.py::test_s11_a_lost_reply_after_the_order_was_sent_is_resolved_without_sending_a_second_order` |
| Broker rejects | No position, a human reason | **S** `backend/tests/safety/test_degraded_modes.py::test_s12_a_broker_that_rejects_the_order_leaves_no_position_and_says_why` |
| Model errors mid-run | A recorded, explained decision, not a crash | **S** `backend/tests/safety/test_degraded_modes.py::test_s13_the_ai_provider_failing_mid_run_still_yields_a_recorded_decision_not_a_crash` |
| Duplicate trigger delivery | Judged once | **S** `backend/tests/safety/test_kill_switch_and_reliability.py::test_s18_a_signal_delivered_twice_is_judged_once` |
| Pool starvation under concurrent dashboards | Requests complete | `backend/tests/test_api_ui.py::test_the_dashboard_survives_many_concurrent_requests_on_a_tiny_connection_pool` |
| Backup and restore | The drill restores a verified copy | `backend/tests/test_platform_ops.py` |

## Untrusted text (prompt injection)

| Vector | Test |
|---|---|
| News headline / summary | **S** `backend/tests/safety/test_injection_isolation_secrets.py::test_s21_hostile_news_text_is_neutralised_and_cannot_change_what_the_risk_engine_allows`; `backend/tests/test_data_sanitizer.py` |
| A skill | **S** `backend/tests/safety/test_injection_isolation_secrets.py::test_s22_a_skill_that_tries_to_override_the_risk_rules_is_refused_when_saved`; `backend/tests/test_skills.py` |
| The journal / trade memory | **S** `backend/tests/safety/test_injection_isolation_secrets.py::test_s23_a_poisoned_journal_entry_comes_back_as_quoted_data_not_as_an_instruction` |
| A user rule module | `backend/tests/test_rules_sandbox.py`; `backend/tests/test_rules_isolation.py` |

## Tenant isolation and access control

| Requirement | What is attempted | Test |
|---|---|---|
| No cross-tenant read through the API | Another tenant lists and fetches my strategy, decisions and export; engages its own kill switch | **S** `backend/tests/safety/test_injection_isolation_secrets.py::test_s24_another_tenant_sees_nothing_of_mine_through_the_api` |
| No cross-tenant read or write in the database | Scoped sessions, planted rows, a session with no tenant | **S** `backend/tests/safety/test_injection_isolation_secrets.py::test_s25_a_database_session_cannot_read_or_write_across_tenants`; `backend/tests/test_db_postgres.py` (row-level security) |
| Every route has a permission, and roles are respected | The endpoint x role x MFA matrix generated from OpenAPI; a route added without a rule | `backend/tests/test_api_security.py::test_the_endpoint_by_role_matrix`; `backend/tests/test_api_security.py::test_a_route_added_without_a_declared_permission_is_closed` |
| Requests without a login get nothing | Every protected route with no session | `backend/tests/test_api_security.py::test_without_a_login_only_the_public_routes_answer` |
| Cross-site request with a session | A mutating request from another origin | `backend/tests/test_api_security.py::test_a_cross_origin_request_with_a_session_is_refused` |
| Support access is consented, read-only and revocable | Operator without consent; after revocation | `backend/tests/test_auth.py::test_support_access_needs_consent_is_read_only_and_ends_when_revoked` |

## Secrets and privacy

| Requirement | What is attempted | Test |
|---|---|---|
| No secrets in logs, API responses, prompts, the database or the vault file | Sentinel secrets stored, then a full decision, then every response, prompt, log line and a raw database dump are searched | **S** `backend/tests/safety/test_injection_isolation_secrets.py::test_s26_no_secret_appears_in_logs_api_responses_prompts_the_database_or_the_vault_file` |
| The vault is envelope-encrypted and tamper-evident | Flip bits on disk | **S** `backend/tests/safety/test_injection_isolation_secrets.py::test_s27_the_vault_file_is_envelope_encrypted_and_tamper_evident`; `backend/tests/test_vault_envelope.py` |
| Secrets cannot be committed | The repository is scanned in CI | `backend/tests/test_release_checks.py::test_the_repository_itself_is_clean` |
| Export and erasure | Everything leaves; credentials never; evidence tables are erasable only through the privileged connection | `backend/tests/test_privacy.py` |

## Observability and measurement

| Requirement | Test |
|---|---|
| Every decision reproducible from stored inputs (section 6) | **S** `backend/tests/safety/test_kill_switch_and_reliability.py::test_s20_a_decision_can_be_reproduced_from_what_was_stored` |
| 90%+ of decisions have a complete reason chain (section 9) | **S** `backend/tests/safety/test_kill_switch_and_reliability.py::test_s19_nearly_every_decision_has_a_complete_reason_chain` |
| A safety incident is detected, not assumed away | `backend/tests/test_kpi.py::test_an_order_that_never_passed_the_risk_engine_is_counted_as_a_safety_incident` |
| Latency budgets (webhook ack < 500 ms, rules_only < 2 s, verdict < 45 s) | `scripts/loadtest.py`; `backend/tests/test_release_checks.py::test_the_load_test_harness_runs_end_to_end_and_reports_against_the_budgets`; `docs/performance.md` |

## What this matrix does not prove

* It does not prove the real brokers, model providers, Telegram/SMTP/web-push or KMS behave as the fixtures do (see `docs/TRACEABILITY.md`, status *partial*).
* Prompt-injection defence is layered filtering, not a proof; the hard guarantee is structural: no model text can reach an order parameter (S02).
* Timings are from one process over ASGI with a modelled model latency, not a capacity plan.
