# Module 1 checklist: requirement -> file -> test

Evidence run (2026-10-18, Windows 11, Python 3.12, Postgres 16 + pgvector via Docker):
`uv run python scripts/dev.py ci` = ruff + ruff format, mypy (42 files, strict on `app.core`), import-linter
(3 contracts kept), 178 tests (161 SQLite-side + 17 Postgres) passing, 99.4% combined branch coverage (floor 95%).
`docker compose up --wait`: api, worker, postgres, redis healthy; `/health`, `/ready`, `/metrics`, `/api/v1/meta`
verified over HTTP. SQLite compose variant verified (`/ready` OK). `npm run build` succeeded.

| Requirement | Implementation | Proof (tests) |
|---|---|---|
| FR-M1-02 instrument master (canonical <-> venue symbol, specs, unknown fails closed) | `app/core/instruments.py`, `app/core/data/instruments.yaml`, table `instrument` seeded in migration | `test_core_config_clock_instruments.py::test_instrument_master_round_trip`, `::test_unknown_instrument_fails_closed`, `::test_duplicates_rejected`; `test_db_sqlite.py::test_migration_up_down_up` (seed rows) |
| FR-M11-02 tenant isolation, `tenant_id` on every table, RLS, per-request tenant context | `app/platform/db/{models,session,ddl}.py`, `migrations/versions/0001_initial_schema.py` | `test_db_sqlite.py::test_every_table_has_tenant_id_except_documented_exemptions`, `::test_orm_tenant_guard_hides_other_tenants`, `::test_tenant_criteria_not_cached_across_tenants`, `::test_cross_tenant_write_refused`, `::test_scoped_bulk_update_and_delete_cannot_touch_other_tenant`, `::test_missing_tenant_context_fails_closed`; Postgres: `test_db_postgres.py::test_rls_enabled_and_forced_on_every_tenant_table`, `::test_cross_tenant_reads_return_nothing`, `::test_no_tenant_context_sees_zero_rows`, `::test_cross_tenant_insert_and_modify_blocked`, `::test_app_role_cannot_bypass_rls`. Mutation check: replacing the policy with `USING (true)` made 2 of these fail |
| Append-only decisions/orders/audit | triggers in `ddl.py`; order lifecycle = `order_event` rows | `test_db_sqlite.py::test_append_only_tables_reject_update_and_delete[x8]`; `test_db_postgres.py::test_append_only_enforced_for_app_role_and_owner[x8]` (privilege revoked + trigger + TRUNCATE) |
| FR-M11-07 audit log, tamper-evident | `app/platform/audit.py` | `test_audit_chain_verifies_and_detects_tamper`, `test_audit_detects_deleted_row`, `test_audit_is_per_tenant`, `test_audit_concurrent_writers_keep_chain_linear` (SQLite); `test_audit_chain_postgres_verify_tamper_concurrency` (advisory lock + superuser tamper) |
| FR-M11-12 self-host bundle, default tenant | `deploy/docker-compose*.yml`, `Dockerfile`, `app/platform/bootstrap.py` | `test_bootstrap_default_tenant_idempotent_and_deterministic`, `test_api.py::test_default_tenant_bootstrapped_on_startup`; compose run (manual, evidence above) and CI `compose` job |
| FR-M12-04 structured logs + correlation id, metrics, tracing hooks | `app/core/logging.py`, `app/api/metrics.py`, `app/core/telemetry.py`, middleware in `app/api/main.py` | `test_logging.py` (redaction table, end-to-end JSON, correlation nesting, level), `test_api.py::test_metrics_endpoint_counts_requests`, `::test_request_id_header_roundtrip_and_generation` |
| NFR Privacy/Security: no secrets in logs | `redaction_processor` runs last in the chain | `test_logging.py::test_end_to_end_json_log_redacts_and_correlates`, `::test_secret_values_in_strings_are_redacted`, `::test_uuids_and_short_numbers_are_not_mangled` |
| Config: layered, LIVE refused without flag, anti-drift docs | `app/core/config.py`, `app/core/docsgen.py`, `docs/config-reference.md`, `docs/schemas/*.json` | `test_core_config_clock_instruments.py::test_live_environment_refused_without_flag`, `::test_precedence_file_lt_env_lt_init`; `test_docs_fresh.py` (x3); `test_architecture.py::test_env_example_matches_settings` |
| Domain contracts (PRD s4/5/8) with Decimal, frozen, JSON-schema export | `app/core/models/*`, `app/core/enums.py` | `test_core_models.py` (round-trip x16, frozen/strict x16, naive datetime, NaN/zero prices, verdict bounds, risk-decision invariants) |
| Principle 1: no LLM text can become an order parameter | `OrderIntent.params_origin: Literal["risk_engine"]`, Decimal-only fields, `AdvisoryLevels` kept off `OrderIntent` | `test_order_intent_params_cannot_come_from_text`, `test_advisory_levels_never_flow_into_intent` |
| Interfaces (Protocols) + injectable Clock/IdGenerator | `app/core/interfaces.py`, `app/core/clock.py` | `test_interfaces_and_fakes.py` (9 conformance cases + behaviour), `test_uuid7_is_time_ordered_and_versioned` |
| Principle 5/7 enforcement (core SDK-free, risk pure) | `[tool.importlinter]` in `pyproject.toml` | `test_architecture.py::test_project_import_contracts_hold`, `::test_contract_mechanism_detects_a_violation` (negative control), `::test_core_has_no_wall_clock_or_uuid4_calls` |
| API shell: health/ready, error model, request id, SSE, tenant dependency | `app/api/*` | `test_api.py` (14 tests incl. degraded readiness without DSN leak, 422/404/500 error bodies with no stack trace, multi-tenant fails closed, SSE heartbeat + cancellation) |
| Migrations up/down on both backends | `migrations/` (Alembic, hand-reviewed) | `test_migration_up_down_up` (SQLite), `test_migration_down_up_on_postgres` |
| Test harness (fakes, builders, DB fixtures, 100% gate placeholder) | `tests/{conftest,builders,fakes,dbutil}.py` | used by every suite; 100% branch gate for `app/risk`/`app/execution` to be switched on in Modules 3/4 |
| CI | `.github/workflows/ci.yml` | not executed locally (GitHub only); same commands run locally via `dev.py ci` |
| Frontend shell | `frontend/` (Vite + React 19 + TS) | `npm run build` OK; no component tests yet (Module 7) |

## Coverage notes
* Coverage is measured in one combined run (SQLite + Postgres). Without `TEST_DATABASE_URL` the SQLite-only run reaches
  98.4% (floor 90%) because the Postgres RLS/DDL branches need a database.
* `app/worker.py` and `app/core/telemetry.py` (enabled path, OTLP exporter wiring) now have tests; OTLP delivery to a real
  collector is not exercised.
* 5 uncovered lines remain, all defensive error arms (listed in HANDOFF).
