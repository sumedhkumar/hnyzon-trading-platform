# Module 8 checklist: requirement -> file -> test

Scope: FR-M11-01, 03..11, FR-M9-07 verification, the non-functional sweep, PRD section 11, the Phase 0/1 exit evidence, and the traceability audit.
Every FR in the PRD has an entry in [`TRACEABILITY.md`](TRACEABILITY.md) (generated from `traceability.yml`, validated against the code).

**Evidence run (2026-10-25, Windows 11, Python 3.12, Postgres 16 via pgserver):** `uv run python scripts/dev.py ci` = ruff + format, mypy (209 files), 8 import contracts kept, **1825 tests passed / 8 skipped (Redis)**,
**96.66 % combined branch coverage** (floor 95 %), risk engine and executor at 100 % branches, 8 agent evals, Vitest 36, secrets scan 0, claims lint 0, traceability valid (126 requirements);
Playwright **72 passed** (two servers, axe on every page incl. sign-in and account); `scripts/loadtest.py` all budgets met (`performance.md`); `scripts/audit_deps.py` clean (pip-audit, npm audit);
`dev.py release-gate` prints the green/red table (the long steps above were run individually).

**Not verified against the real thing:** Stripe, Razorpay and AWS KMS (mock transports and a fake client); managed identity providers (generated RSA keys and a mock JWKS); the
container sandbox (a stand-in launcher; no container runtime here); real brokers, model providers, Telegram/SMTP/web push. **For people, not code:** legal opinion, penetration
test, insurance, counsel sign-off (see the PRD section 11 table at the end of `TRACEABILITY.md`).

## 1. Authentication, roles, MFA (FR-M11-01, FR-M11-03)
| What | Where | Proof |
|---|---|---|
| `AuthProvider` protocol; `NoAuth` (dev), `LocalAuth` (scrypt + TOTP + revocable sessions + lock-out), `JwtAuth` (RS256/JWKS) | `app/platform/auth.py`, `auth_factory.py` | `test_auth.py` (primitives, RFC 6238 vector, sessions, lock-out, MFA enrolment and replay, JWT claims/forgery/alg confusion/outage) |
| Roles owner / trader / viewer / admin and permissions; MFA required to go live, manage users, erase data | `ROLE_PERMISSIONS`, `MFA_REQUIRED` | `test_auth.py::test_roles_grant_least_privilege_and_going_live_needs_mfa` |
| Every route declares a permission; unclassified routes are closed; global dependency | `app/api/security.py` (`POLICY`, `authorize`) | `test_api_security.py::test_every_route_is_classified_and_the_policy_names_no_ghost_routes`, `::test_a_route_added_without_a_declared_permission_is_closed` |
| **Endpoint x role x MFA matrix generated from the OpenAPI route table** | same | `test_api_security.py::test_the_endpoint_by_role_matrix` (4 roles x every operation x MFA on/off), `::test_without_a_login_only_the_public_routes_answer` |
| Login, logout, status, setup (one-time code), MFA enrol/confirm, users, roles | `app/api/account.py` | `test_api_security.py` (sign-in flow, users and roles, cross-origin refusal, empty setup token) |
| `LIVE` or multi-tenant with `auth_mode=none` refuses to start | `Settings._real_money_and_tenants_need_login` | `test_api.py`, safety S28 |
| Actions attributed to a user id, never an e-mail | `Principal.actor` | `test_api_security.py::test_actions_are_attributed_to_the_signed_in_user_not_an_email` |
| UI: sign-in / first-run setup, account page (MFA, compliance, plan, people, support access, your data), role chip, sign-out, support-session banner | `frontend/src/pages/{Login,Account,Admin}.tsx`, `api/auth.tsx` | Vitest `auth.test.tsx` (8), Playwright `auth.spec.ts` (3, incl. axe on the sign-in page) |

## 2. Key vault (FR-M11-04)
| What | Where | Proof |
|---|---|---|
| AES-256-GCM data key per secret (AAD = the secret's name), wrapped by `LocalKms` or `AwsKms`; rotate the KEK without decrypting; revoke; masked display | `app/platform/vault_envelope.py`, `vault_factory.py` | `test_vault_envelope.py` (12) |
| Legacy `LocalEncryptedVault` file migrated on first use (original kept as `.legacy`) | `EnvelopeVault._ensure` | `test_platform_wiring.py::test_the_vault_is_envelope_encrypted_and_a_legacy_file_is_migrated_on_first_use` |
| Tamper and swap detection | AAD binding | `test_vault_envelope.py`, safety S27 |
| Trade-only scope verified at link time; withdrawal-capable keys refused | `app/brokers/linking.py` (Module 4) | `test_broker_linking.py` |
| **No secret in logs, API responses, prompts, the database or the vault file** | scan engine `app/platform/secret_scan.py` | safety S26 (sentinel secrets through a full decision, every GET, the prompts, captured logs, a raw SQLite dump) |

## 3. Compliance gates (FR-M11-08)
| What | Where | Proof |
|---|---|---|
| Document versions, acceptance records (append-only), declared jurisdiction, country hint (header / time zone, never trusted) | `app/platform/compliance.py`, migration `0009` | `test_compliance_quotas.py` |
| Region policy: India live execution off by default; managed edition clears nothing until an operator records a clearance with a reference; self-host allows unlisted regions; operator flags `IN_LIVE_DHAN=true` | `RegionPolicy`, `region_policy` | `test_compliance_quotas.py`, `test_platform_wiring.py`, `test_api_security.py::test_india_stays_switched_off_until_the_operator_flag_clears_it` |
| **Enforced in code, not only the UI:** `StrategyLifecycle.transition(LIVE)` and the executor's pre-flight for every live order (fail closed if unreadable) | `app/backtest/promotion.py`, `app/execution/executor.py`, `app/platform/live_gate.py` | `test_backtest_promotion.py`, `test_execution_executor.py`, `test_api_security.py::test_going_live_needs_mfa_then_compliance_then_evidence` |
| "Not investment advice" in the UI footer, `/meta`, README; legal text drafts for counsel | `docs/legal/*`, `Shell.tsx` | `test_release_checks.py`, `auth.spec.ts` |
| **Marketing-claims linter** (banned phrases, required disclaimers) in the release gate | `scripts/lint_claims.py` | `test_release_checks.py` |

## 4. Quotas and billing seams (FR-M11-05/06)
| What | Where | Proof |
|---|---|---|
| Plans as data (`config/plans.yaml`), usage derived from stored rows, quota checks on strategies/brokers/live, plan AI-spend and trigger allowance feed the intake (queue or bypass, never drop) | `app/platform/quotas.py`, `app/triggers/ingest.py` | `test_compliance_quotas.py`, `test_platform_wiring.py`, `test_api_security.py::test_the_free_plan_stops_a_third_strategy_and_a_live_broker` |
| Stripe and Razorpay: signature verification, plan change from a verified event only, checkout seams | `app/platform/billing.py`, `/api/v1/billing/webhooks/{provider}` | `test_compliance_quotas.py`, `test_api_security.py::test_billing_webhooks_change_the_plan_only_when_signed` |

## 5. Privacy, admin, isolation, first run (FR-M11-09..12)
| What | Where | Proof |
|---|---|---|
| Export (all tenant tables, no credentials); erase user; **erase tenant including append-only evidence through a privileged connection**, vault entries and archived prompts, receipt without personal data; retention job | `app/platform/privacy.py` | `test_privacy.py` (SQLite and Postgres, triggers restored afterwards) |
| Admin console (health, plan, audit-chain check) and **consented, time-limited, read-only, audited support access** | `app/platform/impersonation.py`, `app/api/account.py` | `test_auth.py`, `test_api_security.py` |
| Isolated execution seam for user rule code: throw-away container, no network, read-only, non-root, resource limits | `app/rules/isolation.py`, `deploy/rule-worker.Dockerfile` | `test_rules_isolation.py` |
| First-run guide keeps real money off; compose defaults to local sign-in | `GET /api/v1/onboarding`, `deploy/*.yml` | `test_api_ui.py::test_the_first_run_guide_walks_through_the_safe_order_and_keeps_real_money_off` |
| Redaction before LLM calls | `app/llm/redact.py` (Module 5) | `test_llm_layer.py`, safety S26 (prompts) |

## 6. Safety E2E suite (`backend/tests/safety`, 32 scenarios; map in `safety-matrix.md`)
Orders and risk (S01-S06, S29, S30), degraded modes and chaos (S07-S13), kill switch / reconciler / dedupe / journal (S14-S20), prompt injection (S21-S23), tenant isolation (S24-S25),
secrets and boot guard (S26-S28). `test_release_checks.py` fails if the matrix names a test that does not exist or a scenario is missing from the matrix.

## 7. Performance (`scripts/loadtest.py`, `performance.md`)
Webhook ack p95 < 500 ms, rules_only p95 < 2 s, ai_filter p95 < 45 s against a latency-modelled model, 50 triggers/min sustained with no trigger stuck. A miniature run is a test.

## 8. Security (`docs/security/`)
STRIDE threat model with residual risks; secrets scanner (`scripts/scan_secrets.py`, tested, clean over the repository); dependency audit (`scripts/audit_deps.py`; the run found and fixed one advisory,
`certifi`); pen-test scope and rules of engagement; incident response runbook with drills. **A penetration test has not been done** (human).

## 9. Phase 0 exit (`scripts/phase0_demo.py`, `test_phase0_exit.py`)
One alert through the real application with its stored reason chain and baseline; risk-engine sizes for gold/MT5, RELIANCE/Dhan and BTC/Bybit equal independent hand calculations; one order placed and re-sent idempotently
through Paper, MT5, Dhan-sandbox and Bybit-testnet adapters (fixture venues).

## 10. Phase 1 evidence (`phase1-runbook.md`, `scripts/kpi_report.py`, `GET /api/v1/analytics/kpis`, `teaching-notes.md`)
KPI queries for PRD section 9 (orders outside limits, kill-switch success, reasoning completeness, ECE history, AI vs baseline, cost per judged trigger, latency) with the Phase 1 exit criteria
reported as MET / NOT MET / CANNOT TELL; `test_kpi.py` includes a planted safety violation that must be counted.

## 11. Traceability and the release gate
`docs/traceability.yml` -> `docs/TRACEABILITY.md` (126 requirements; every entry has a summary, code and tests; partial/human/deferred entries say what is missing; PRD section 11 annotated; section 12
questions with defaults). `uv run python scripts/dev.py release-gate` prints a green/red table over lint, format, types, import contracts, tests (+coverage), safety, risk/executor 100% branches,
agent evals, frontend checks, Playwright + axe, secrets, claims, traceability, dependency audit and performance.

## Gaps found and closed while building
* **Empty `HNYZON_SETUP_TOKEN` would have meant "no setup code needed"** - an empty value is now ignored and a random code is used (`test_an_empty_setup_token_setting_never_means_no_code_is_needed`).
* **The broker factory built Bybit/Dhan DEMO accounts with the mainnet/live URL**, which the adapters (correctly) refuse; DEMO now uses the testnet/sandbox URL (found by the factory test).
* The audit log recorded e-mail addresses as actors/targets, which erasure could never remove: actors are now opaque user ids.
* Retention and erasure need DELETE on tables the runtime role could only insert into (`notification_log`, `llm_cache`): granted narrowly in migration `0009`.
* `GET /api/v1/status` is public (status page) while everything else is closed by default.
* A position closed by the kill switch has no close price, so its journal entry stays "incomplete" until venue history supplies one - the KPI shows that instead of inventing an outcome.
* The WebSocket chart feed did not authenticate; it now refuses a connection with no readable session before accepting it.
* Playwright found that typing into a field while a modal dialog was still closing is lost - tests now wait for the dialog to close (a human cannot type that fast).

## Deferred / not verified (be explicit)
* Real-service verification of everything listed at the top; OAuth sign-in beyond JWT verification; a hosted status page; Sentry-style error tracking; pgvector recall index; Windows MT5 worker pool; the debate agent and
  skill marketplace (P2); Redis task queue / multi-process workers (embedded supervisors remain the supported topology).
* Lighthouse; a manual screen-reader pass; a load test beyond one process.
