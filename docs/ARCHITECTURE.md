# Architecture

Source of truth: `../../PRD.md`. This file describes what exists after Module 8 and the rules every later change must keep.
Principles in one line each: **the LLM proposes, code disposes** (the last gate has no LLM); **fail closed**; **every decision has a reason chain**;
**paper before live**; **brokers and data providers are plug-ins**; **measure the AI against a baseline**; **no custody, trade-only keys**.

## One decision, end to end

```mermaid
flowchart LR
    SRC["Trigger sources<br/>TradingView / EA / manual / sandboxed rule"] --> ING["TriggerIngestor<br/>auth, dedupe, budget, queue"]
    ING --> DSP["Dispatcher<br/>single-flight, modes"]
    DSP --> PIPE
    subgraph PIPE["DecisionPipeline (app.pipeline)"]
        direction LR
        S["Verified snapshot<br/>(blocks before LLM spend)"] --> B["Baseline<br/>rules-only counterfactual"]
        B --> C["Context pack<br/>bounded, hashed"]
        C --> A["Analysts x4<br/>(parallel, partial failure ok)"]
        A --> J["Judge<br/>direction-locked, skeptical"]
        J --> R["RISK ENGINE<br/>pure, no LLM, no I/O"]
    end
    PIPE --> JRN[("Append-only journal<br/>decision, reports, risk, baseline")]
    R -->|"approved + auto + calibrated"| EXE["Executor<br/>the ONLY order path"]
    R -->|"approved, manual"| UI["Dashboard: confirm / reject<br/>(or signed one-time link)"]
    UI --> EXE
    EXE --> BRK["Broker adapter<br/>Paper / MT5 / Dhan / Bybit"]
    BRK --> REC["Reconciler + outcome sync"]
    REC --> MEM[("Outcomes, calibration,<br/>trade memory, A/B")]
    MEM -.->|"recall, track record,<br/>calibration gate"| PIPE
```

## Package boundaries

```mermaid
flowchart TB
    subgraph edge["Edge"]
        API["app.api<br/>REST, SSE, WebSocket, approval pages"]
        UI["frontend/ (React)<br/>served at /"]
    end
    COMP["app.composition<br/>the ONE place everything is wired (Stack)"]
    subgraph orchestration["Orchestration"]
        PIPE["app.pipeline"]
        BT["app.backtest<br/>replay, cache, costs, promotion"]
        JOB["app.platform.jobs / supervisor / backup / ops_metrics"]
        NOT["app.notifications"]
    end
    subgraph llmside["LLM side (cannot reach orders)"]
        LLM["app.llm"]
        AGT["app.agents"]
        SKL["app.skills"]
        RUL["app.rules (sandbox)"]
    end
    subgraph domain["Deterministic side"]
        RISK["app.risk (pure)"]
        EXE["app.execution"]
        BRK["app.brokers"]
        MEM["app.memory"]
        TRG["app.triggers"]
        DATA["app.data"]
    end
    PLAT["app.platform<br/>db (RLS, append-only), audit, vault, kv, equity, limits"]
    CORE["app.core<br/>models, enums, Protocols, config, clock/ids"]
    UI --> API --> COMP
    COMP --> orchestration & llmside & domain
    orchestration --> llmside & domain
    llmside & domain --> PLAT --> CORE
```

`app.composition.build_stack` is used by the production app factory, the worker-less self-host process and every API test, so what runs in production is
what the tests exercised. Nothing else constructs the pipeline, executor or schedulers.

## Enforced rules (`backend/tests/test_architecture.py`, `pyproject.toml [tool.importlinter]`, 8 contracts)

| Rule | Why | How enforced |
|---|---|---|
| `app.core` imports no broker/LLM/DB/web SDK, no higher layer | Principle 5; acyclic graph | import-linter, negative-control test |
| `app.risk` imports no agents, brokers, DB, HTTP or LLM; 100% branch coverage | Principle 7: the last gate is pure | import-linter; `dev.py risk-cov` |
| `app.execution` imports no agents, API or LLM SDK; 100% branch coverage; the only caller of broker order methods | the last gate before money | import-linter; grep test; `dev.py exec-cov` |
| `app.llm`, `app.agents`, `app.skills`, `app.rules` import no execution, brokers, risk or pipeline | no model text can reach order parameters | import-linter; `OrderIntent.params_origin == "risk_engine"` |
| `app.triggers` imports no brokers or executor | shadow mode can never trade | import-linter |
| `app.data` / `app.brokers` are plug-ins (no persistence, API or trigger dependencies) | Principle 5 | import-linter |
| Decision journal, risk decisions, orders, fills, audit log, skill and rule versions are append-only | evidence cannot be rewritten | DB triggers (Postgres + SQLite); tests parametrised over `APPEND_ONLY` |
| Strategy state moves only through `StrategyLifecycle.transition`; going live needs a person, paper evidence, calibration; the executor adds two more locks | paper before live | `test_backtest_promotion.py` |
| Mutating API calls take JSON and the API has no CORS; unknown request fields are rejected | CSRF defence without a login (self-host); typos in safety settings are errors | `test_api_ui.py`, `common.Body` |
| Notifications never raise into a trading path, never carry secrets, never act on a GET | FR-M12-09 | `test_notifications.py` |
| Every API route declares the permission it needs; an unclassified route is closed; the endpoint x role x MFA matrix is generated from OpenAPI | FR-M11-03 | `app/api/security.py`, `test_api_security.py` |
| Going live needs a person, paper evidence, calibration, MFA, accepted documents, a declared country and a cleared region - checked at promotion and again before every live order | FR-M9-07, FR-M11-08 | `StrategyLifecycle`, `Executor._live_checks`, `test_backtest_promotion.py`, `test_execution_executor.py` |
| `LIVE` environment or multi-tenant mode with no login refuses to start | FR-M11-01 | `Settings` validator, safety S28 |
| Secrets exist only in the envelope-encrypted vault; none may appear in logs, responses, prompts, the database or backups | FR-M11-04 | safety S26/S27, `scripts/scan_secrets.py` |
| Evidence tables are erasable only through a separate, operator-held privileged connection | FR-M11-09 | `app/platform/privacy.py`, `test_privacy.py` |

## Identity, authorisation and compliance (Module 8)

```mermaid
flowchart LR
    REQ["HTTP request / WebSocket"] --> AUTHZ["authorize (global dependency)<br/>POLICY: route -> permission"]
    AUTHZ --> PROV{"AuthProvider"}
    PROV --> NA["NoAuth (dev only)"]
    PROV --> LA["LocalAuth<br/>scrypt, TOTP, sessions"]
    PROV --> JA["JwtAuth<br/>RS256 / JWKS"]
    AUTHZ -->|"Principal: tenant, role, MFA"| H["handler<br/>tenant_id_dep / actor_dep / require()"]
    H --> LG["PlatformLiveGate<br/>compliance + plan"]
    LG --> LC["StrategyLifecycle.transition(LIVE)"]
    LG --> EX["Executor pre-flight (every live order)"]
```

* `app/platform/auth.py` (providers, roles, permissions, TOTP, support sessions), `app/api/security.py` (the policy table and the dependency), `app/api/account.py` (sign-in, MFA, users, support access).
* `app/platform/compliance.py` (document versions and acceptances, declared jurisdiction, region policy), `app/platform/quotas.py` (plans, usage derived from stored rows, plan limits on intake), `app/platform/live_gate.py` (the one answer to "may this tenant trade real money here?").
* `app/platform/vault_envelope.py` + `vault_factory.py` (data key per secret wrapped by a KMS), `app/platform/privacy.py` (export, erasure, retention), `app/platform/impersonation.py` (consented read-only support access), `app/platform/billing.py` (Stripe/Razorpay seams), `app/rules/isolation.py` (container sandbox seam).
* Audit actors are opaque user ids (`user:<uuid>`), so the append-only audit log never holds an e-mail address.

## Data and tenancy

* The PRD section 8 model lives in `app/platform/db/models.py`; migrations `0001`-`0009` in `backend/migrations` (autogenerated, hand-reviewed; RLS, grants and
  append-only triggers from `app/platform/db/ddl.py`). Every table except `tenant` and the shared `instrument` table has `tenant_id NOT NULL` and RLS on Postgres (ADR 0002).
* Money is `Decimal` end to end (ADR 0003); unknown cost is `None` ("unpriced"), never zero.
* The exact prompt context of every decision is archived by hash (`FileArchive`, include the folder in backups) so a person can re-read what the model saw.

## Runtime topology

Self-host, one process: the API serves the dashboard **and** runs the supervised services - `triggers` (dispatcher), `trigger-release`, `execution` (reconcile ->
square-off -> manage), `jobs` (outcome sync, baselines, rules, calibration, weekly review, brief, integrity, backup). Each has a named state and a restart cooldown
(`app/platform/supervisor.py`). `deploy/docker-compose.yml` adds Postgres (pgvector, non-owner runtime role so RLS is enforced) and Redis; `docker-compose.sqlite.yml` is
the single-container edition; `--profile monitoring` adds Prometheus + Grafana. The `worker` service is reserved for the multi-process split (a Redis task queue is not implemented:
the in-memory queue is per process, so the embedded dispatcher is the supported mode).

## Observability and operations

Structured JSON logs with a correlation id per request and per trigger (secrets redacted last); Prometheus at `/metrics` (request, trigger, decision, order, kill-switch, notification
and job series plus scrape-time gauges from the database: journal completeness, calibration error, LLM spend, open positions, kill switch); alert rules and a Grafana dashboard for the
PRD section 9 safety KPIs in `deploy/monitoring` (tested against the real metric names); backups with a tested restore drill (`docs/runbook-dr.md`); a status endpoint
(`/api/v1/status`). See `docs/notifications.md`.

## Evidence and where to read next
`docs/TRACEABILITY.md` (every PRD requirement -> status, code, tests; what only people can finish), `docs/safety-matrix.md` (every safety requirement -> the scenario that breaks it -> its test), `docs/security/` (threat model, pen-test scope, incident response),
`docs/performance.md`, `docs/phase1-runbook.md`, `docs/HANDOFF.md` (what each module built and what is deferred), the module checklists, `docs/adr/`, `docs/api-reference.md`, `docs/ui-acceptance.md`.
`uv run python scripts/dev.py release-gate` runs everything and prints a green/red table.
