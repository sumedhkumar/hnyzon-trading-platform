# Module 7 checklist: requirement -> file -> test

Scope: FR-M10-01..09, FR-M4-03, FR-M12-01..03, 05..09 (+ the composition root and the gaps carried over from earlier modules).
**Not live-verified:** Telegram, SMTP and web push were exercised with fake transports only (no tokens here); the browser tests run against the
deterministic demo server (`scripts/e2e_server.py`), not against a broker or a real model. Everything else runs the real code.

## Part 0 - the composition root (gap carried from M2/M5/M6)
| What | Where | Proof |
|---|---|---|
| One place wires LLM, data, brokers, risk inputs (with the real `CalibrationService`), pipeline, executor, reconciler, memory, review, rules, jobs, supervisors, notifications | `app/composition.py` (`build_stack`, `Stack`) | every API test builds it; `test_api_ui.py::test_with_background_services_a_trigger_is_processed_without_anyone_calling_the_dispatcher` |
| Boot honours `HNYZON_START_KILL_SWITCH_ENGAGED` before anything can trade | `Stack.start` | `test_api_ui.py::test_starting_with_the_kill_switch_engaged_...` |
| Linked broker accounts are re-created from the database and vault after a restart | `Stack.restore_brokers`, `brokers/factory.py` | `test_api_ui.py::test_linking_a_broker_...` |
| Multi-tenant `recover` / `release_due` iterate every tenant | `Stack._trigger_service`, `_release_service` | composition (tenant source) |
| A duplicate delivery of the running job no longer queues the trigger behind itself (found by the e2e run) | `triggers/dispatcher._wait` | `test_triggers_pipeline.py::test_a_duplicate_delivery_...` |

## Part A - API for the dashboard (`backend/app/api`)
| FR | Endpoint(s) | Proof |
|---|---|---|
| M10-01 reason chain, provenance, confidence + calibration status | `GET /decisions`, `/decisions/{id}` | `test_api_ui.py::test_a_signal_becomes_an_explained_decision...` |
| M10-02 explicit execute; disabled states carry the reason | `execute_state`, `POST /decisions/{id}/confirm|reject` | `::test_every_disabled_execute_state_carries_its_reason`, `::test_rejecting_a_decision_is_final...` |
| M10-03 kill switch, typed confirmation, per-position summary | `GET /kill-switch`, `POST /kill-switch/engage|release` | `::test_the_kill_switch_needs_a_typed_confirmation...` |
| M10-04 auto mode needs a checklist + typed word; promotion with reasons | `POST /strategies/{id}/auto-mode|state` | `::test_strategy_lifecycle_promotion_is_refused_with_reasons_...` |
| M10-05 SSE agent progress, WebSocket + REST chart frames | `GET /events`, `GET /chart/...`, `WS /ws/chart/{tf}` | `::test_the_event_stream_replays_recent_progress`, `::test_the_chart_frame_...` |
| M10-07 environment, brokers | `GET /meta`, `/overview`, `/settings/brokers` | `::test_a_fresh_install_is_safe_and_says_what_is_missing`, `::test_linking_a_broker_...` |
| M10-08 replay drawer data | `GET /decisions/{id}/replay` | `::test_a_signal_becomes_an_explained_decision...` |
| M4-03 skill editor (lint, versions, rollback, test on a past signal), proposals | `/skills*` | `::test_the_skill_editor_lints_versions_rolls_back_and_tests_on_a_past_signal`, `::test_skill_proposals_wait_for_a_person` |
| M5-07 rule builder, rule test | `/rules*` | `::test_rules_can_be_built_checked_tested_and_saved` |
| Settings: limits with read-only system cap and cooling-off, write-only secrets, brokers (trade-only verification, masked) | `/settings/*` | `::test_limits_tighten_at_once_loosen_after_a_cooling_off...`, `::test_secrets_are_write_only...` |
| M8-06 reviews | `/reviews*` | `::test_reviews_run_on_demand_and_are_listed` |
| M9-01/08 backtests (scratch DB, cache, caveat, cost confirmation) | `/backtests*`, `backtest/service.py` | `test_api_backtests.py` (6) |
| OpenAPI + TypeScript types generated and checked in CI | `scripts/gen_openapi.py`, `scripts/gen_ts_client.py` (`dev.py web-check`) | CI step |
| Pool safety: no request opens a second session while holding one | `api/trading.overview` | `::test_the_dashboard_survives_many_concurrent_requests_on_a_tiny_connection_pool` (found by the browser run) |

## Part B - frontend (`frontend/src`)
React 19 + TypeScript + Vite, `lightweight-charts`, `framer-motion`, `lucide-react`; 13 pages + decision/strategy/skill detail views, native-`<dialog>` modals,
CSS-token light/dark themes, PWA manifest + push scaffold. Details and the requirement table: `docs/ui-acceptance.md`.
| Proof | Count |
|---|---|
| Vitest component/unit tests (`src/**/*.test.tsx`): typed confirmation, disabled-execute reasons, kill-switch flow, shell on every page, overview, decision view, API client | 28 |
| Playwright e2e against the real backend (`frontend/e2e`): every page has the env badge + kill switch, the 10-second overview, AI Desk -> decision -> confirm -> close, reject, replay drawer, kill switch engage/release, keyboard, theme, 375 px, strategies/auto mode, skill editor | 65 |
| axe (WCAG 2.1 A/AA): 13 pages x light/dark + decision, replay drawer and kill-switch dialog: **no serious or critical violations** | included above |
| Screenshots of every page (light, dark, 375 px): `docs/screens/*.png` | 17 |

## Part C - notifications and operations
| FR | Implementation | Proof |
|---|---|---|
| M12-01/02 Telegram (P0), e-mail, web push (scaffold); per-event preferences | `notifications/{telegram,email,webpush,service,events}.py`, `settings/notifications` | `test_notifications.py` (17), `test_api_ui.py` |
| M12-09 secrets never included; amounts maskable | `events.render`, `NotifierError` hides URLs/tokens | `test_notifications.py::test_free_text_is_scrubbed...`, `::test_telegram_failures_never_leak_the_token` |
| M12-03 signed one-time approve/reject links (GET shows a page, POST acts) | `notifications/approvals.py`, `api/live.py` | `test_notifications.py` (links), `test_api_ui.py::test_an_approval_link_confirms...` |
| M12-05 supervisors with named states and cooldown restarts | `platform/supervisor.py` | `test_platform_ops.py` (supervisor tests) |
| M12-06 scheduled jobs (session brief, outcome sync, reconcile via the execution loop, weekly review, backup, integrity) | `platform/jobs.py`, `composition._jobs` | `test_platform_ops.py`, `test_api_ui.py::test_jobs_services_status_and_integrity` |
| M12-07 backup + tested restore + DR runbook | `platform/backup.py`, `scripts/backup.py`, `docs/runbook-dr.md` | `test_platform_ops.py` (round trip, tamper, encryption, drill, prune, **Postgres pg_dump/pg_restore**) |
| M12-08 status endpoint | `GET /status` | `test_api_ui.py` |
| Prometheus alerts + Grafana for the PRD section 9 KPIs | `deploy/monitoring/*`, `platform/ops_metrics.py`, `scripts/gen_dashboard.py` | `test_monitoring.py` (every alert/panel metric exists; dashboard matches its generator) |

## Gaps found and closed while building
* First-run deadlock: adding the first allowed instrument is a "loosening" and would have waited 24 hours. A tenant with no stored limits now gets an immediate **initial setup**
  (audited); every later change follows the cooling-off policy.
* The offline `FakeProvider` produced a quote that disagreed with the candle close, so the executor rightly refused every trade ("price moved"). The demo source (`DemoProvider`) builds
  every timeframe and the quote from one price path.
* `overview` opened a session inside another; with enough concurrent tabs/SSE-triggered reloads the pool starved. Fixed and pinned by a tiny-pool regression test.
* Paper `ClosedTrade.fees` ignored the opening commission (Module 6); `live_authorized` was never passed (Module 6); both fixed there.
* Dark-theme contrast on the red buttons (axe), chart region role (axe), animation measured mid-fade (test waits for it).

## Deferred / honest limits
* **Telegram / SMTP / web push not live-verified.** Web push needs `pywebpush` + a VAPID key and was never delivered to a browser.
* Authentication and roles (single owner, every action is `user:owner`) -> Module 8; multi-tenant channel configuration (Telegram chat per tenant) likewise.
* No Redis task queue: the dispatcher queue is in-process, so the supported topology is one API process with the embedded supervisors (the `worker` service is a placeholder).
* Chart-poll and webhook-schedule persistence + API (M2 gap) remain code-configured; rules replaced the main use. `HNYZON_NSE_HOLIDAYS_FILE` is user-supplied (no bundled movable-holiday list).
* Lighthouse performance scoring was not run (axe covers accessibility; bundle sizes: ~150 kB gzip app + ~57 kB lazy chart chunk).
* The skill "test on a past signal" shows which sections each agent would receive; it does not re-run the model (that would cost money and is what Backtests are for).
* Screenshots are generated by the e2e suite against demo data; refresh with `E2E_SCREENS=1 uv run python scripts/dev.py e2e`.
