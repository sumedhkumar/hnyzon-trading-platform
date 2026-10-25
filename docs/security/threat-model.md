# Threat model (STRIDE)

Scope: the Hnyzon application as built through Module 8 - API and dashboard, trigger intake, the decision pipeline (LLM analysts + judge), the
risk engine, the executor and broker adapters, the database, the key vault, notifications, and the operator tooling. Method: STRIDE per trust
boundary, then the residual risks and the checks that keep each mitigation true. This is an engineering analysis, not a penetration test; the
test scope is in [`pentest-scope.md`](pentest-scope.md).

## What is worth attacking

| Asset | Why it matters | Where it lives |
|---|---|---|
| Ability to place or close orders | Direct financial loss | `app/execution` (the only order path), broker credentials in the vault |
| Broker and API credentials | Trade-scoped keys still move money; model keys cost money | envelope-encrypted vault file; never in the database, logs, prompts or responses |
| The decision journal and audit log | Evidence; also personal trading data | append-only tables, hash-chained audit log |
| Sessions and accounts | Anyone signed in as the owner can trade | `auth_session` (token hash only), `app_user` (scrypt hash, TOTP secret) |
| Risk limits and the kill switch | The last gate | `risk_limits`, `kill_switch`; changes are audited, loosening waits 24 h |
| Tenant separation (managed edition) | One tenant must never see or affect another | `tenant_id` + row-level security + ORM guard |

## Trust boundaries

1. **Internet -> API.** Browsers (signed-in people), TradingView and EAs (signed webhooks), billing providers (signed webhooks), approval links in messages.
2. **Untrusted text -> prompts.** News, calendar text, chart labels, skills, journal summaries, rule output. All of it is data, never instructions.
3. **Model -> code.** The model's output is parsed against a schema and can influence *whether* a trade is proposed, never its size, stop, target or venue.
4. **Application -> database.** Runtime role without UPDATE/DELETE on evidence tables and without bypass of row-level security.
5. **Application -> broker.** Trade-scoped keys read from the vault at call time.
6. **Application -> operator.** Backups, the privileged erasure connection, the admin console, support access.
7. **User rule code -> host.** Sandboxed child process, optionally a throw-away container.

## STRIDE

| | Threat | Mitigation in the code | Proof that it holds |
|---|---|---|---|
| **S**poofing | Stealing or guessing a session | 256-bit random token, only its SHA-256 stored; `HttpOnly; SameSite=Strict` cookie; 12 h expiry; revocation; scrypt passwords; lock-out after 5 failures; generic failure messages; TOTP with replay protection | `test_auth.py`, `test_api_security.py` |
| | Forged identity-provider token | RS256 only; `alg=none` and HMAC confusion refused; issuer, audience, expiry and key id checked; unknown key or unreachable JWKS fails closed | `test_auth.py` (JWT tests) |
| | Forged webhook / billing callback | Per-credential token or HMAC with timestamp window and single-use signatures; Stripe and Razorpay signatures verified before a plan changes; failures look identical | `test_triggers_auth_ratelimit.py`, `test_api_security.py::test_billing_webhooks_change_the_plan_only_when_signed` |
| | Forged approval link | Signed, expiring, single-use; GET only shows a page, POST acts | `test_notifications.py` |
| | First visitor claims the owner account | The first owner needs the one-time setup code printed in the server log or set by the operator | `test_api_security.py::test_first_run_setup_needs_the_code_and_works_once` |
| **T**ampering | Altering the journal, orders or audit log | Append-only triggers (Postgres and SQLite); runtime role cannot UPDATE/DELETE them; audit log is hash-chained and verified nightly; erasure only through a separate privileged connection | `test_db_*`, `test_privacy.py` |
| | Altering the vault file | AES-GCM with the secret's name as associated data: edits and swaps fail authentication | `test_vault_envelope.py`, safety S27 |
| | A model or a prompt changes order parameters | Order parameters are produced by the pure risk engine; `OrderIntent.params_origin` is fixed; judge extras are ignored | safety S02, `test_core_models.py` |
| | Cross-site request forgery | No CORS, JSON-only mutating routes, SameSite=Strict, `Origin` check on mutating requests carrying a session | `test_api_security.py::test_a_cross_origin_request_with_a_session_is_refused` |
| **R**epudiation | "I never confirmed that order" | Every action is audited with a user id (never an e-mail); confirmations record the person; support sessions record the operator; login and failed logins are audited | `test_api_security.py::test_actions_are_attributed_to_the_signed_in_user_not_an_email` |
| **I**nformation disclosure | Secrets in logs, responses, prompts, notifications, the database | Redaction last in the log chain; secrets write-only through the API; prompts redacted before the model; notifications mask secrets and optionally amounts; broker keys only in the vault | safety S26, `test_logging.py`, `test_notifications.py` |
| | Cross-tenant reads | Row-level security + ORM guard + tenant from the verified principal; export is tenant-scoped | safety S24/S25, `test_db_postgres.py` |
| | Account enumeration | Same error and similar timing for unknown account and wrong password | `test_auth.py` |
| | Personal data surviving erasure | Audit log holds only opaque ids; erasure removes rows, archived prompts and vault entries and writes a receipt without personal data | `test_privacy.py` |
| **D**enial of service | Webhook floods; runaway model spend | Layered rate limits, size cap, per-strategy and per-plan budgets that queue or bypass to rules-only instead of dropping | `test_triggers_auth_ratelimit.py`, `test_platform_wiring.py` |
| | A hostile rule loops or allocates | Wall-clock kill, CPU and memory limits, output cap, optional container with a PID limit | `test_rules_sandbox.py`, `test_rules_isolation.py` |
| | Database pool starvation | No request holds two sessions; pool sizes configurable; regression test | `test_api_ui.py` (tiny-pool test) |
| | Login brute force | Per-account lock-out with expiry; scrypt cost | `test_auth.py` |
| **E**levation of privilege | A viewer or trader reaching owner actions | Every route is classified; unclassified routes are closed; the role x endpoint matrix is generated from OpenAPI; MFA required for going live, user management and erasure | `test_api_security.py` |
| | Skipping paper or compliance to reach live | Promotion only through `StrategyLifecycle.transition`; the executor re-checks the live gate on every order | safety S05/S06, `test_backtest_promotion.py` |
| | Support access escalating | Read-only, owner-granted, expires and dies with revocation, cannot grant further access | `test_auth.py::test_support_access_needs_consent_is_read_only_and_ends_when_revoked` |
| | Prompt injection making the system act | Untrusted text neutralised and fenced; skills scanned; no tools given to the model; and structurally, text cannot reach an order parameter | safety S21-S23 |
| | Sandbox escape from user rule code | Static validation + restricted interpreter + audit hook + limits; container isolation available | `test_rules_sandbox.py` |

## Residual risks (what this model does not remove)

1. **Compromised host or operator.** Anyone with the master key and the vault file can decrypt secrets; anyone with the table-owner database URL can erase evidence. Mitigation is operational (KMS in the managed edition, separate roles, access logging); the audit hash chain makes silent edits detectable, not impossible.
2. **Prompt injection is mitigated, not solved.** Filters can be evaded by new phrasings. The structural defence (a model cannot set size, stop, venue or send an order) bounds the damage to a bad *proposal*, which still passes the risk engine and, by default, a person.
3. **Third parties.** Brokers, data vendors, model providers and the identity provider can be wrong, down or hostile. Their failure modes are covered by fail-closed behaviour, not by trust.
4. **Real-venue behaviour is unverified.** MT5, Dhan and Bybit adapters were validated against fixtures; live differences (rate limits, rejections, partial fills) can surface only against real accounts.
5. **Side channels and timing.** Login timing is only roughly equalised; no work was done against traffic analysis.
6. **Supply chain.** Dependencies are pinned in lock files and audited with `scripts/audit_deps.py`; a compromised upstream release could still arrive between audits.
7. **Single-process queue.** The in-memory trigger queue is lost on a crash; at-least-once delivery relies on the sender retrying and on startup recovery of stored triggers.

## Keeping this true

* `scripts/scan_secrets.py` (committed credentials) and `scripts/lint_claims.py` run in `scripts/dev.py release-gate`.
* `scripts/audit_deps.py --strict` runs in CI where the network is available.
* The safety suite (`backend/tests/safety`) is the executable half of this document; `docs/safety-matrix.md` maps each requirement to its test.
* Review this document whenever a new trust boundary appears (a new broker, a new notification channel, a new way to sign in).
