# HANDOFF

Running log for the module-by-module build (prompts in `../../prompts`). Update at the end of every module.

## Module 8: Platform hardening + release (DONE, 2026-10-25)

### What exists
* **Identity and access:** `app/platform/auth.py` (NoAuth / LocalAuth scrypt + TOTP + revocable sessions + lock-out / JwtAuth RS256-JWKS; roles owner, trader, viewer, admin; MFA before going live, user
  management and erasure), `app/api/security.py` (every route declares a permission; unclassified routes are closed), `app/api/account.py` (sign-in, MFA, users, consented support access). `LIVE` or
  multi-tenant with no login refuses to start. Migration `0009`.
* **Key vault:** `vault_envelope.py` (AES-256-GCM data key per secret wrapped by `LocalKms` or `AwsKms`; rotate, revoke, masked, legacy migration), `vault_factory.py` is the one place a vault is built.
* **Compliance and plans:** `compliance.py` (versioned documents, acceptances, declared country, region policy, operator flags), `live_gate.py` (asked at promotion and before every live order), `quotas.py`
  (plans in `config/plans.yaml`, usage derived from stored rows, plan limits feeding trigger intake), `billing.py` (Stripe/Razorpay signature checks and checkout seams), `docs/legal/*` (drafts for counsel).
* **Privacy and operations:** `privacy.py` (export, erasure through a privileged connection incl. append-only evidence, retention job `retention` at 03:30), `impersonation.py`, `app/rules/isolation.py` (container sandbox),
  `GET /api/v1/onboarding` (first-run guide), `app/memory/kpi.py` + `GET /api/v1/analytics/kpis` + `scripts/kpi_report.py`.
* **Evidence:** `backend/tests/safety/` (32 end-to-end scenarios) + `docs/safety-matrix.md`; `scripts/{loadtest,scan_secrets,lint_claims,audit_deps,traceability,phase0_demo,kpi_report}.py`; `docs/{TRACEABILITY,performance,phase1-runbook,teaching-notes,module-8-checklist}.md`; `docs/security/{threat-model,pentest-scope,incident-response}.md`; ADRs 0009 and 0010.
* **Frontend:** sign-in / first-run, Account page, role chip, sign-out, support banner, getting-started card, admin console. Vitest 36, Playwright 72 (incl. a second server with sign-in on and TOTP).
* **Release gate:** `uv run python scripts/dev.py release-gate` (green/red table); `dev.py ci` also runs the secrets scan, the claims linter and the traceability check.

### How to run and verify
* `uv run python scripts/dev.py ci` (needs `TEST_DATABASE_URL` for the Postgres half, `TEST_PG_BIN` for the backup drill); `... release-gate` for everything including e2e, audit and performance; `... safety` for just the scenarios.
* Demo: `uv run python scripts/phase0_demo.py`; load test: `uv run python scripts/loadtest.py`; KPIs: `uv run python scripts/kpi_report.py`.
* Self-host sign-in: set `HNYZON_AUTH_MODE=local` (the compose files default to it); read the one-time setup code from the process output (or set `HNYZON_SETUP_TOKEN`) and create the owner in the browser.

### Public interfaces later work must use
* **New route:** add `("METHOD", "/path/{id}"): Permission` to `app/api/security.POLICY`; use `tenant_id_dep` and `actor_dep` (they now read the verified principal); call `require(request, Permission.X)` when the permission depends on the body.
* **New live-order path:** call `LiveGate.live_blockers` (the executor already does; it is the only order path).
* **New secret:** store it through the `KeyVault` Protocol only; never in a table, a log, a prompt or a response (the leak test searches for it).
* **New table with tenant data:** add it to `models.py`, the migration (RLS + grants; append-only if evidence) and check that `privacy.export` / `erase_tenant` cover it (they iterate `Base.metadata`).
* **New safety property:** add a scenario to `backend/tests/safety/` and a row to `docs/safety-matrix.md` (a test fails if the matrix and the suite disagree).

### Deviations from the module prompt (and why)
1. The managed identity provider (Clerk/Auth0/Supabase) is integrated as **JWT/JWKS verification**, not a vendor SDK: sign-in UI, passwords, OAuth and the provider's own MFA stay with the provider.
2. Billing takes **no real payments**: signature verification, plan changes from verified events and checkout seams only, as the prompt said.
3. Plan usage is **derived** from strategies, broker accounts, trigger events and `llm_usage` instead of a second counter table that could drift.
4. The Phase 0 fan-out is one alert through the real application on the paper broker plus the same sized idea through each venue adapter against fixture venues (the strategy model is one broker per strategy).
5. `make release-gate` is `uv run python scripts/dev.py release-gate` (no make on Windows, ADR 0001).

### Deferred / not verified (be explicit)
* **Never run against the real service:** Stripe, Razorpay, AWS KMS, a managed identity provider, Telegram/SMTP/web push, Anthropic, MT5/Dhan/Bybit, a container runtime for the rule sandbox.
* **For people:** legal opinion per jurisdiction, penetration test (scope in `docs/security/pentest-scope.md`), insurance review, counsel sign-off on `docs/legal/*`, the wording of user communication. See the PRD section 11 table in `TRACEABILITY.md`.
* Not built (stated in `TRACEABILITY.md`): pgvector recall index, hosted status page, error-tracking service, debate agent, skill marketplace, Windows MT5 worker pool, Redis task queue / multi-process workers, OAuth beyond JWT verification.
* A position closed by the kill switch has no close price until venue history supplies one: its journal entry shows "outcome missing" rather than an invented number.

---

## Module 7: Dashboard + notifications/ops (DONE, 2026-10-24)

### What exists
* `app/composition.py`: the composition root (`build_stack` -> `Stack`): everything wired once; used by the production factory (`create_production_app`), `scripts/e2e_server.py`
  and every API test. `Stack.start()` honours `HNYZON_START_KILL_SWITCH_ENGAGED`, restores linked brokers, and starts the supervised services.
* `app/api/*`: decisions (reason chain, provenance, replay stages, confirm/reject), trading (positions, orders, kill switch, reconciliation, overview), strategies (+ promotion and
  auto-mode checklist), skills + rules + proposals, settings (limits with read-only system cap, brokers, write-only secrets, notifications, jobs, audit, services, status),
  research (weekly reviews, backtests), live (SSE hub, chart frames over WebSocket/REST, signed approval pages). `docs/api-reference.md` is generated; OpenAPI and TypeScript
  types are generated and checked (`dev.py web-gen` / `web-check`).
* `app/notifications/*` (Telegram, e-mail, web-push scaffold, per-event prefs, masking, signed one-time links), `app/platform/{supervisor,jobs,backup,ops_metrics}.py`,
  `app/backtest/service.py` (dashboard-triggered replay in a scratch DB), `app/data/providers/demo.py` (offline data consistent across timeframes),
  `app/brokers/factory.py`. Migration `0008`.
* `frontend/`: React 19 + TS + Vite dashboard (13 pages), Vitest (28) and Playwright + axe (65). `deploy/monitoring/` (Prometheus rules, Grafana dashboard).
* Docs: `module-7-checklist.md`, `ui-acceptance.md`, `notifications.md`, `runbook-dr.md`, `api-reference.md`, rewritten `ARCHITECTURE.md`; screenshots in `docs/screens/`.

### How to run and verify
* Dashboard from source: README "Run it yourself". Deterministic demo: `uv run python scripts/e2e_server.py` (frozen clock, scripted model, demo data).
* `uv run python scripts/dev.py ci` (adds `web-check` and `web-test`); `uv run python scripts/dev.py e2e` for the browser suite; `E2E_SCREENS=1` refreshes screenshots.
* Backups: `scripts/backup.py backup|verify|restore|drill|prune`; DR procedure in `docs/runbook-dr.md`.

### Public interfaces later modules must use
* **Auth (Module 8):** every route takes `tenant: UUID = Depends(tenant_id_dep)` and `actor: str = Depends(actor_dep)` (currently `user:owner`). Replace those two dependencies with the
  authenticated principal and add a permission dependency per route; nothing else in the API layer needs to change.
* **Compliance (Module 8):** hook `StrategyLifecycle.transition(... LIVE)` and the pipeline's `live_authorized` computation; the notification service already takes the tenant on `emit`.
* **Vault (Module 8):** everything reads secrets through the `KeyVault` Protocol (`get_secret/put_secret/revoke`); swap the implementation in `composition._default_vault`.
* **Metrics:** add series to `OpsMetrics` and an alert/panel; `test_monitoring.py` fails if a rule or panel names a metric that does not exist.

### Deviations from the module prompt (and why)
1. `openapi-typescript` needs the TypeScript compiler API, which TypeScript 7 no longer ships, so `scripts/gen_ts_client.py` generates the request types and route table instead.
2. Lighthouse was not run; axe (WCAG 2.1 A/AA, light + dark, dialogs open) is the accessibility proof.
3. The multi-process worker split is not built (no Redis task queue); the embedded supervisors are the supported topology.
4. Admin is an inert placeholder in the self-hosted edition (it needs roles, Module 8).

### Deferred / not verified (be explicit)
* Telegram, SMTP and web push were never exercised against the real services. Authentication and roles (everything is `user:owner`). Multi-tenant notification channels.
* Chart-poll/webhook schedule persistence + API (M2 gap); bundled NSE movable-holiday list; Arq worker. Lighthouse scoring.
* Recorded in `module-7-checklist.md`: gaps found and closed (first-run limits deadlock, demo quote/candle mismatch, nested-session pool starvation, duplicate-delivery race).

---

## Module 6: Deterministic + memory + backtest (DONE, 2026-10-24)

### What exists
* `app/rules`: sandboxed user rules (static validation + separate `python -I` worker with restricted builtins, PEP 578 audit hook,
  rlimits, wall-clock kill), immutable `rule_module` versions, `RuleRunner` (once per bar -> normal trigger), no-code `builder`,
  three examples. `docs/rules-sandbox.md`.
* `app/pipeline/baseline.py`: the rules-only counterfactual for every directional trigger (same risk engine), `walk_forward`,
  `BaselineResolver`. The journal also stores features, a trade summary + embedding (`trade_memory`) per decision.
* `app/memory`: metrics catalog, calibration (`CalibrationService` = the risk engine's `CalibrationSource`), A/B + skipped-trade
  analysis, recall (`TradeMemory` = `MemoryRecall`), `OutcomeSync`, `check_chains` (reason-chain completeness), `WeeklyReviewService`,
  CSV/Parquet export. `app/api/analytics.py` -> `/api/v1/analytics/{metrics,ab,calibration,equity,costs,journal-health,export.csv,caveats}`.
  `docs/metrics.md`.
* `app/backtest`: `ReplayEngine` (same dispatcher/pipeline/executor/PaperBroker, FakeClock, bar paths), `ClockGuardedProvider`
  (look-ahead guard), `CachedLLM` (+ "cached judgment" label), per-venue `costs`, `walkforward`, `promotion`
  (`StrategyLifecycle`, `PromotionPolicy`). `docs/backtest.md`.
* Migration `0007` (`rule_module`, `calibration_snapshot`, `trade_memory`, `llm_cache`, `weekly_review`, extra `baseline_result`
  columns). Checklist: `docs/module-6-checklist.md`.

### Public interfaces later modules must use
* **Composition root (Module 7):** construct `CalibrationService(db, clock, ids)` and pass it to `RiskInputsAssembler(calibration=...)`;
  `TradeMemory(db)` as `PipelineDeps.memory`; schedule `BaselineResolver.resolve_open`, `OutcomeSync.run_once`,
  `CalibrationService.recompute` and `WeeklyReviewService.run` per tenant (they are idempotent); run `RuleRunner.run_strategy` on bar
  close for strategies with `config.rule`.
* **Going live:** only `StrategyLifecycle.transition(... StrategyState.LIVE, actor="user:...", acknowledge_real_money=True)`; the
  pipeline derives `ExecutionRequest.live_authorized` from `strategy.state`. Expose it through the strategies API with a typed
  confirmation (Module 7) and tenant/region flags (Module 8).
* **Backtests UI:** `ReplayReport.as_dict()` (includes `caveat`, `cost_note`, `fingerprint`, cache hit/miss counts); show the caveat
  next to every result. Replay in a scratch database; share only the LLM-cache database between runs (`tests/replay_rig.py`).
* `platform.actors.is_automated(actor)` is the one definition of "not a person".

### Deviations from the module prompt (and why)
1. Recall is cosine over the latest 500 resolved summaries computed in Python (hashing embedder), not a pgvector index (P1;
   interface unchanged, see checklist).
2. The replay engine takes the trigger source as a callable (`recorded_signals` / `rule_signals`) instead of owning ingestion, so it
   works with any bar provider and with the unmodified dispatcher.
3. Paper `ClosedTrade.fees` now include the opening fee (a correctness fix); no existing test depended on the old value.

### Deferred / not verified (be explicit)
* Journal erasure (FR-M8-09) -> Module 8. pgvector index. OS-level isolation for rules from untrusted users (Phase 2).
* Fee-model rates are defaults to verify; the MQL5 sample is not compiled here.
* Nothing in Module 6 is wired into a running app yet (supervisors, schedules, API routers for rules/backtests/promotion): Module 7.

---

## Module 5: Agents + skills (DONE, 2026-10-24)

### What exists
* `app/llm`: Anthropic provider (official SDK, `claude-sonnet-5-5` fast / `claude-opus-5-5` deep from settings), OpenAI-compatible
  provider, deterministic `FakeLLM` (scripts, failure injection, record/replay cassettes), `ResilientLLM` (per-tier timeouts,
  jittered retries, outbound redaction), pricing table (unknown model = unpriced), `AccountingLLM` + `UsageStore` writing
  `llm_usage`, cost report (`python -m app.llm.report`).
* `app/agents`: versioned prompt templates, JSON salvage, schemas, bounded hashed context packs, four analysts, the judge,
  the eval harness (`python -m app.agents.evals`, 8 golden scenarios, prompt baseline gate).
* `app/skills`: format/parser/linter/semver, security loader, per-tenant repository with immutable versions + rollback,
  section retrieval, `SkillDiffProposal` with human approval, 9 starter skills.
* `app/pipeline`: `DecisionPipeline` (the `TriggerProcessor`), `RiskInputsAssembler`, `DecisionJournal`, context archive,
  track record. Migrations `0005` (skills) and `0006` (equity snapshots, risk-decision execution fields).
* Checklist: `docs/module-5-checklist.md`; ADR 0008 (the LLM boundary).

### Public interfaces later modules must use
* **Wiring (Module 7):** build `PipelineDeps` (see `tests/pipe_rig.py` for a complete example) and pass
  `DecisionPipeline(deps)` as `processor=` to `create_app` / `build_runtime`. Set `llm_provider=anthropic` and store the key at
  vault key `anthropic:api_key`; the default is the offline fake.
* **Manual confirmation (Module 7 UI):** a decision approved by risk but needing confirmation returns `ProcessResult("judged",
  "...waiting for manual confirmation")`; the confirm endpoint should rebuild `RiskDecision` from `risk_decision` (all
  execution fields are stored) and call `Executor.execute(..., confirmed_by=user)`.
* **Module 6:** implement `MemoryRecall` (recall), a `CalibrationSource` (replace `UncalibratedSource`), write `baseline_result`
  rows (the track record already reads them), and `Outcome` rows are consumed by `DbTrackRecord`. `EquityStore` holds the
  equity curve for analytics.
* **Strategy config** is `core.strategy_config.StrategyConfig` (unknown keys rejected): `broker_key`, `execution_mode`
  (manual|auto), `data_venue`, `product_type`, `agents.{roster,judge_fallback,news_limit,recall_k}`, `budget.*`, `single_flight`.
  The trade profile is the `strategy.profile` column.

### Deviations from the module prompt (and why)
1. The orchestrator lives in `app/pipeline` (not `app/agents`) so the LLM-side packages cannot import the risk engine or executor.
2. Structured outputs (`output_config.format`) are opt-in on the Anthropic provider; the default relies on the prompt, JSON salvage and
   validation retries (the schema subset accepted by the API was not verifiable without a key).
3. The eval harness's CI run uses scripted responses (it proves plumbing, guards and properties); real-model runs are manual (`--real`).
4. `decision` is append-only, so cost rows are attached to it after the fact (`llm_usage` stays mutable).

### Deferred / not verified (be explicit)
* **Not live-verified:** Anthropic and OpenAI-compatible providers. Run `python -m app.agents.evals --real` with a real key before relying on them.
* FR-M3-13 debate, per-analyst small-model routing, chart screenshots in the pipeline, real memory recall, calibration (Module 6).
* Prompt caching is not used yet (system prompts are short; revisit when context packs approach the budget).

---

## Module 4: Execution + broker adapters (DONE, 2026-10-24)

### What exists
* `app/brokers`: `PaperBroker` (reference), `BybitBroker` (v5 signed REST), `DhanBroker` (v2 super orders), `Mt5Broker`
  (official package, lazy import), shared plumbing (`base.py`: credentials, error classification), `linking.py`
  (trade-only verification + attestation), `registry.py`. Facts and differences: `docs/brokers.md`.
* `app/execution`: `Executor` (the only order path), `ExecutionStore`/`KillSwitchStore`, lifecycle state machine,
  `Reconciler`, `OutcomeRecorder`, `SquareOffService` + `plan_square_off`, `PositionManager` + `plan_management`,
  `ExecutionSupervisor` (the loop: reconcile -> square-off -> manage per tenant).
* DB: `position_record` (+`mgmt_state`), `kill_switch`, migrations `0003`/`0004` (RLS on both).
* Tests: conformance suite (24 behaviours x 4 brokers) against stateful fake venues in `backend/tests/venues/`;
  executor/reconciler/square-off/management/supervisor/Postgres tests; `dev.py exec-cov` enforces 100% branch coverage of
  `app/execution`. Checklist: `docs/module-4-checklist.md`; ADR 0007; `docs/mt5-saas-design.md`.
* Demo: `uv run python scripts/phase0_demo_execution.py`.

### Public interfaces later modules must use
* **Module 5/6 (orchestrator):** build an `ExecutionRequest` from the persisted decision + `RiskDecision` and call
  `Executor.execute` - nothing else may call a broker order method (grep test + import contracts). Provide
  `confirmed_by` when `risk.requires_manual_confirm`; `live_authorized` only from the Module 8 promotion logic.
* **Module 6 (memory/analytics):** `OutcomeRow` is written by the reconciler/`OutcomeRecorder` (R = (pnl - fees) / risk_amount,
  `BREAKEVEN_R` 0.05); `position_record.mgmt_state` holds `initial_sl`, `partial`, `break_even`, `trailing`.
* **Module 7 (ops/UI):** run one `ExecutionSupervisor` per process; wire `Reconciler(alert=, pause=)` to notifications and to
  strategy state; `ReconcileReport`/`Mismatch` are the alert payloads. Square-off lead time is `lead_minutes` (default 15).
* **Strategy config key read here:** `profile` (scalp|intraday|swing|positional; default intraday).
* Intent tags `product:CNC` / `product:NRML` select the Dhan product (default MIS).

### Deviations from the module prompt (and why)
1. Bybit/Dhan attribution uses the strategy prefix embedded in the client order id (`venue_client_id(key, venue, strategy_id)`),
   because those venues have no per-position tag; MT5 uses the magic number (ADR 0007).
2. `HistorySource.close_info` takes `since` (the position's open time).
3. Dhan entries are super orders (both legs mandatory); a missing target is rejected rather than invented.
4. "Recorded-fixture contract tests" are stateful fakes that implement the documented endpoints and verify signatures,
   not captured live traffic (no credentials were available).

### Deferred / not verified (be explicit)
* **Not live-verified:** every order endpoint of Bybit, Dhan and MT5 (docs-derived fakes only). Do a manual demo-account run
  before any real money: link keys with `link_broker`, place the smallest order, compare with the venue UI.
* Dhan: reducing a position does not resize the remaining super-order legs; Dhan rejects calls from non-whitelisted IPs.
* Bybit hedge mode is unsupported by design. MT5 for SaaS is design-only (`docs/mt5-saas-design.md`).
* Redis-backed tests were not re-run in this environment (no Docker); they passed when Module 2 was verified.
* No scheduler wires `ExecutionSupervisor` into `create_app` yet (Module 7 owns process supervision).

### Bugs found and fixed while building (kept as tests)
* Reconciler treated a venue-dropped tag as a closed position (now matches by id regardless of tag).
* Postgres returns scale-12 Decimals: `mgmt_state` text is normalised (`test_execution_postgres`).
* The reconciler's "still unknown" branch was unreachable; replaced by an informational mismatch.

---

## Module 3: Risk engine (DONE, 2026-10-22)

### What exists
`app/risk` (pure: no DB, network, clock or randomness): `assess(inputs, limits, ruleset_version)` -> `RiskDecision` with a
complete ordered reason chain; 23 veto rules evaluated in a fixed order, ATR/profile levels with advisory hints, sizing that
rounds DOWN per venue, reductions that never compound, confidence gate, liquidation guard, India rules, kill-switch state
machine, limit-change policy (tighten now, loosen after 24 h), `python -m app.risk.explain`. `RiskLimitsRepository`
(audit-logged) + migration `0003`. 100% branch coverage (`dev.py risk-cov`), 13/13 mutations killed (`dev.py mutation`).
Checklist: `docs/module-3-checklist.md`; rule table: `docs/risk-rules.md` (generated).

### Public interfaces
* Build `RiskInputs` from the verified snapshot (`app.data.health.assess` first), `AccountState`, open positions, the live
  `provider.instrument_spec()`, calendar blackout and the strategy's `RiskLimits`; persist the returned `RiskDecision`
  (it carries `entry_price`, `risk_amount`, `risk_pct_used`, `pause_strategy` for the executor and outcome maths).
* `SYSTEM_HARD_CAP_RISK_PCT = 2` is not overridable; `RULESET_VERSION` is stored on every decision.

---

## Module 2: Data layer + trigger engine (DONE, 2026-10-19)

### What exists
* `app/data`: resilience (TTL cache, stale-on-error, backoff, breaker), indicators (Decimal, hand-verified), market hours
  (DST-correct, fail-closed holidays), untrusted-text sanitizer, providers (Fake, CSV replay, Bybit, Dhan, MT5, yfinance,
  registry, point-in-time guard), snapshot builder + quality checks + prompt block, news + sentiment, economic calendar +
  blackout, data-health (what blocks risk), chart bridge.
* `app/triggers`: normalisation (TradingView / generic / MQL5 / manual / scheduled), webhook auth (token + HMAC, replay
  protection, generic 401), sliding-window rate limiter, credentials lifecycle, ingest -> dedupe -> budget -> persist ->
  enqueue, single-flight, validated status machine with append-only history, event bus (memory / Redis), dispatcher with
  `TriggerProcessor` seam + `ExecutionGate`, scheduler (APScheduler) and chart poller, Arq adapter, runtime wiring.
* `app/platform`: `KeyValueStore` (memory + Redis), `LocalEncryptedVault` (Fernet). Migration `0002`.
* API: `POST /api/v1/webhooks/{credential_id}`, `POST/GET /api/v1/triggers`, `GET /api/v1/triggers/{id}`,
  `GET /api/v1/triggers/stream` (SSE, resumable), `/api/v1/webhook-credentials` (create/list/rotate/revoke).
* Tests: 659 total (97.8% combined coverage); docs: `data-contracts.md`, `webhooks.md`, `trigger-flow.md`, ADR 0005/0006,
  `module-2-checklist.md`.

### Public interfaces later modules must use
* **Module 3 (risk):** call `app.data.health.assess(snapshot)`; `usable=False` => veto naming `blocking`. Use
  `calendar.blackout(...)` (fails open with a note) separately from `assess` (fails closed). Sizing must use the live
  `provider.instrument_spec()`, never the static seed.
* **Module 4 (executor):** MUST call `ExecutionGate.check(mode)` before any broker call; `app.triggers` is import-linted
  against `app.execution`/`app.brokers`, so the executor depends on triggers, never the reverse.
* **Module 5 (agents):** implement `TriggerProcessor.process(event, ctx)` and pass it to `create_app(processor=...)` /
  `build_runtime(processor=...)`. `ctx.ai_review=False` means skip the LLM (rules_only / budget bypass); `ctx.mode is SHADOW`
  means judge but never gate. Wrap any external text with `app.data.sanitizer` (`wrap_clean` for stored headlines).
* **Module 6 (replay):** providers take `as_of`; wrap in `PitGuardedProvider`; `StaticNewsProvider` / `StaticCalendar` /
  `CsvReplayProvider` are the replay sources; `FakeClock` drives time.
* Strategy `config` JSON keys read by the pipeline: `budget.{max_triggers_per_hour,max_llm_usd_per_day,on_exceed}`,
  `single_flight` (`queue`|`coalesce`), `process_when_market_closed`.

### Deviations from the module prompt (and why)
1. FakeProvider is stateless (pure function of seed+index) rather than a mutable walk, so history is prefix-stable across
   `as_of` and O(n) to generate.
2. `trigger_event` gained `admitted_at` (budget accounting) and `coalesced_into`; `trigger_status_history` and
   `webhook_credential` are new tables with RLS; the history table is append-only.
3. Webhooks accept `token` mode in addition to HMAC (TradingView cannot sign) - ADR 0006.
4. Migrations now call frozen DDL helpers per revision (`ddl.revision_0001_*`, `pg_*`) so adding tables never changes old
   revisions.
5. A strategy trades ONE instrument on ONE timeframe in v1; mismatching signals are rejected (422) instead of guessed.
6. Rate-limit order: per-IP (before auth) then per-tenant (after auth).

### Deferred / not verified (be explicit)
* **Not live-verified:** Dhan (fixtures from docs; run `scripts/live_smoke_dhan.py`), MT5 (fake SDK only), Finnhub, the
  weekly calendar feed and every RSS URL in `news_feeds.yaml`. Bybit public data IS live-verified.
* **NSE holidays:** `holidays_nse.yaml` lists only the fixed national dates for 2026 and is `verified: false`; movable
  holidays are NOT included yet, so on those days the market is treated as open (with a visible note). Fill it from the NSE
  circular before trading NSE instruments. Other years are treated as closed (fail closed).
* Schedules and chart-poll rules can be registered in code (`TriggerScheduler.add`, `ChartPoller.add_rule`) but there is
  no API/persistence for them yet and neither is started by `create_app` (UI + storage land with Module 7); the poller is
  disabled by default.
* `Dispatcher.release_due` / `recover` operate on the default tenant only (multi-tenant tenant listing arrives with
  Module 8). `app.worker` is still a heartbeat placeholder; Arq is adapter-tested with a fake pool only and has no
  `WorkerSettings` yet.
* The in-memory KV/queue are per process: use Redis for several API workers. The in-memory queue is lost on restart
  (`recover` re-enqueues from the database).
* Strategy `config` keys are read defensively but not schema-validated yet.
* The sanitizer is defence in depth, not a guarantee against prompt injection; the hard guarantee is that no order
  parameter can come from LLM text (Module 1 model tests).
* LLM spend accounting reads `llm_usage`; nothing writes it until Module 5 (budget therefore only limits trigger counts now).
* Kronos was not evaluated here (Module 6 owns that).

### Bugs found and fixed while building (kept as tests)
* A malformed Dhan payload was cached before validation, so a bad response could poison the cache; validation now runs
  inside the cached fetch (`test_malformed_chart_response_fails_closed`).
* A hostile chart-indicator label made of ordinary letters passed the character whitelist; labels now also go through the
  sanitizer (`test_hostile_indicator_names_and_values_are_dropped`).
* Budget-queued triggers were never released automatically; a periodic release loop now runs with the dispatcher
  (`test_runtime_release_loop_frees_budget_queued_triggers_without_manual_calls`).
* The container entrypoint broke when edited with Windows line endings; `.gitattributes` forces LF and the Dockerfile strips CR.
* A test fixture leaked a patched `default_tenant_id` into other tests; it now uses `monkeypatch`.

### How to run the Redis tests locally
`docker run -d --name hnyzon-redis-test -p 56379:6379 redis:7-alpine` then `$env:TEST_REDIS_URL="redis://localhost:56379/15"`.

---

## Module 1: Foundation (DONE, 2026-10-18)

### What exists
* Repo skeleton, `uv` project (`pyproject.toml`, `uv.lock`), `scripts/dev.py` task runner + `Makefile` wrapper,
  CI workflow, Dockerfile, two compose bundles (Postgres+Redis, SQLite-only), Vite/React 19 shell.
* `app.core`: enums, frozen Pydantic v2 contracts (Decimal money), Protocols (`MarketDataProvider`, `Broker`,
  `LLMProvider`, `KeyVault`, `Notifier`, `Clock`, `IdGenerator`), `SystemClock/FakeClock/uuid7`, layered
  `Settings`, instrument master (+seed YAML), JSON logging with redaction/correlation, OTel hooks, generated docs.
* `app.platform`: SQLAlchemy 2 models for the PRD s8 data model, Alembic migration `0001`, Postgres RLS +
  append-only triggers, tenant-scoped `Database.session(tenant_id)`, hash-chained `AuditLog`, default-tenant bootstrap.
* `app.api`: app factory, `/health`, `/ready`, `/metrics`, `/api/v1/meta`, error model, SSE helper, tenant dependency.
* Tests: 178 (161 offline + 17 Postgres), 99.4% combined branch coverage. See `module-1-checklist.md` for the FR -> test map.

### Public interfaces later modules must use
* Build time/ids through `Clock` / `IdGenerator` only (a test scans `app/core`).
* Open DB work with `async with db.session(tenant_id) as s`. `db.admin_session()` is for bootstrap/tests only.
* Append audit entries with `app.platform.audit.append(...)` (retrying) or `AuditLog.record` inside your own transaction.
* Add tables by editing `models.py`, generating a new Alembic revision, and extending `ddl.py` if the table needs
  RLS/append-only (tenant tables get RLS automatically through `tenant_tables()`; append-only needs `APPEND_ONLY`).
* Reuse `tests/builders.py`, `tests/fakes.py`, fixtures `sqlite_db` and `pg` (Postgres, needs `TEST_DATABASE_URL`).

### How to run (Windows)
```
$env:UV_PROJECT_ENVIRONMENT="$HOME\.venvs\hnyzon"     # keeps the venv out of OneDrive
uv sync
uv run python scripts/dev.py ci                        # lint, mypy, import contracts, tests
# Postgres/RLS tests: start a database and set TEST_DATABASE_URL, e.g.
docker run -d --name hnyzon-pg-test -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=hnyzon_test -p 55432:5432 pgvector/pgvector:pg16
$env:TEST_DATABASE_URL="postgresql+asyncpg://postgres:postgres@localhost:55432/hnyzon_test"
uv run python scripts/dev.py test-pg
# Full stack
Copy-Item deploy/.env.example deploy/.env ; uv run python scripts/dev.py up   # then http://127.0.0.1:8000/ready
```

### Deviations from the module prompt (and why)
1. `make ci` -> `uv run python scripts/dev.py ci` (no make on Windows; user-approved, ADR 0001).
2. `order` table is named `orders` (SQL reserved word) and lifecycle is split into immutable `orders` + append-only
   `order_event` (the prompt said "orders append-only"; this is the only way state can still change).
3. Alembic directory is `backend/migrations` (not `alembic/`) because a local folder named `alembic` shadows the
   installed package for linters/import resolution.
4. `instrument` is the single deliberate table without `tenant_id` (shared reference data, read-only to the app role).
5. User table is `app_user` (`user` is reserved in Postgres).
6. The docker image's `POSTGRES_USER` is a superuser (bypasses RLS by Postgres rules). That is the migration owner
   only; the app and the tests' RLS assertions use `hnyzon_app` (NOSUPERUSER, NOBYPASSRLS).

### Deferred (with reason)
* Anchoring the audit chain head outside the DB (anti-superuser tamper): Phase 3 hardening.
* 100% branch gates for `app/risk` and `app/execution`: activate when those packages exist (Modules 3/4).
* Auth/roles: multi-tenant mode intentionally fails closed (401) until Module 8; single-tenant uses the default tenant.
* Redis is used only for the readiness probe so far; locks/rate limits arrive with Module 2.
* The CI workflow and gitleaks/pip-audit/`npm audit` steps were written but not run locally (GitHub-hosted).
* pgvector extension is installed in the image but no vector column exists yet (Module 6 trade-memory recall).
* OTLP export is wired (`HNYZON_OTEL_ENDPOINT`) and unit-tested against an in-memory exporter, but not yet run against a real
  collector; trace context propagation across the job queue arrives with Module 2.

### Gap closure pass (2026-10-18, after the first Module 1 sign-off)
* Combined SQLite + Postgres coverage: `dev.py ci`/`test` now runs one `--cov` pass (Postgres included when
  `TEST_DATABASE_URL` is set) with floors of 95% combined / 90% SQLite-only. Result: 99.4% combined (was 92% SQLite-only).
* Worker: `run()` takes an injectable `stop` event and `alive_file`; heartbeat/stop behaviour is tested.
* Telemetry: enabled path tested (in-memory exporter), OTLP/HTTP exporter wired, each request is a span carrying the
  correlation id; provider is module-local, flushed on shutdown.
* Branch tests added for config file errors, type-layer NULL/naive/NaN handling, tenant-guard edge cases (admin session,
  Tenant-row writes, cross-tenant delete), audit retry exhaustion, DDL role validation, app resource shutdown.
* New endpoint `GET /api/v1/tenant` exercises the scoped-session dependency end to end (verified over RLS in compose).
* Remaining uncovered lines (5): trivial error arms in `models/base.py`, `audit.py`, `session.py`, `v1.py`, `worker.py`.

### Bugs found and fixed while building (kept as regression tests)
* Tenant filter built from lambda criteria was cached per code object and leaked tenant A's id into tenant B's queries.
* SSE heartbeat helper called `aclose()` on the source while the cancelled `__anext__` task was still unwinding.

### Open items for the next module (Module 2: data layer + triggers)
* Provider implementations must accept `as_of` (point-in-time) and return `Candle`/`Tick` from `app.core.models`.
* Trigger dedupe key is `TriggerEvent.dedupe_key()`; the DB enforces `unique(tenant_id, dedupe_key)`.
* Sanitizer for untrusted text belongs in `app.data`; `NewsItem.sanitized` is the flag the context builder will require.
* Seed instrument values (lot sizes, margins) are illustrative; verify against each broker before live use.


## MT5 local login (Login / Password / Server)
* `REQUIRED_FIELDS[MT5] = (login, password, server)`; `Mt5Broker(credentials=..., terminal_path=...)` logs the local terminal in
  (`initialize`/`login`), re-logs in if the terminal switched account, refuses investor passwords, warns if Algo Trading is off.
* New setting `HNYZON_MT5_TERMINAL_PATH`; link API refuses a second MT5 account (409). Settings UI renders the three fields.
* Still NOT verified against a real terminal: do the demo-account run described in `docs/brokers.md`.


## First-run setup (connect MT5 + TradingView, then start)
* `scripts/run_local.py` / `run_app.bat` start the real app on this PC (state in `.local/`: SQLite db, vault, key). First screen = `frontend/src/pages/Setup.tsx`, gated by `GET /api/v1/setup/status` (`wizard`; switch off with `HNYZON_SETUP_WIZARD_ENABLED=false`; `e2e_server.py` has it off unless `--wizard`).
* `POST /setup/start` applies default risk limits (every instrument that has an MT5 mapping) and a starter strategy (EURUSD M15, paper state) routed to the linked MT5 account; idempotent. The old Getting-started card is gone from Overview (the `/onboarding` endpoint remains).
* TradingView: `app/data/mcp_stdio.py` (stdio MCP client) + `app/data/tradingview.py` drive the local `tradingview-bridge` (Node, CDP on port 9222). A decision now reads the visible indicator values of the user chart (`[CHART INDICATORS]` in the chart analyst context). The bridge sets the chart symbol/timeframe to the decision instrument. Screenshots are not used yet.
* Not verified end to end: linking with a real MT5 password through the screen, and a full decision using TradingView values.
