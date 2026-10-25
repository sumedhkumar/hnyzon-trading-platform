# Hnyzon

Hybrid AI trading platform (trigger -> LLM analysts -> deterministic risk engine -> broker adapter -> dashboard).
Spec: [`../PRD.md`](../PRD.md). Build prompts: [`../prompts`](../prompts). Status: Modules 1 (foundation) and 2 (data layer + trigger engine) complete,
see [`docs/HANDOFF.md`](docs/HANDOFF.md). Modules 1-7 are built (data + triggers, risk engine, execution + brokers, agents + skills,
rules + memory + backtest, dashboard + notifications + ops) and Module 8 (platform hardening: sign-in and roles, envelope-encrypted vault, compliance gates, quotas, privacy, safety suite, release gate) is built; what only people can do is listed in [`docs/TRACEABILITY.md`](docs/TRACEABILITY.md).

**Safety defaults:** environment `PAPER`, live execution disabled (`HNYZON_LIVE_EXECUTION_ENABLED=false`); `LIVE` is
refused unless explicitly enabled (and refused without a login). Hnyzon is software that runs your own configured strategies: it is **not investment advice**, and no performance is promised.

## Quick start (Windows PowerShell)
```
$env:UV_PROJECT_ENVIRONMENT="$HOME\.venvs\hnyzon"
uv sync
uv run python scripts/dev.py ci        # lint + types + import contracts + tests
Copy-Item deploy/.env.example deploy/.env   # then set HNYZON_SECRET_KEY (see the comment inside)
uv run python scripts/dev.py up        # API on http://127.0.0.1:8000  (/ready, /metrics, /api/v1/meta)
```
Single-container SQLite edition: `docker compose -f deploy/docker-compose.sqlite.yml up -d --build`.
Frontend: `cd frontend; npm ci; npm run dev` (proxies `/api` to :8000).

## Run it yourself (no accounts, no network, no money)
```
$env:UV_PROJECT_ENVIRONMENT="$HOME\.venvs\hnyzon"
uv run python scripts/dev.py web-install ; uv run python scripts/dev.py web-build      # builds the dashboard (needs Node 20+)
$env:HNYZON_SINGLE_TENANT="true"
$env:HNYZON_SECRET_KEY = uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
$env:HNYZON_DATABASE_URL = "sqlite+aiosqlite:///./hnyzon.sqlite3"
uv run alembic -c backend/alembic.ini upgrade head
uv run uvicorn app.api.main:create_production_app --factory --app-dir backend --port 8000
```
Open http://127.0.0.1:8000. The defaults are safe: PAPER environment, the offline demo data source (`HNYZON_DATA_PROVIDER=fake`), a scripted
model (`HNYZON_LLM_PROVIDER=fake`) and a paper broker. First steps in the UI: *Settings > Risk limits* (allow an instrument - until you do,
nothing can trade), *Strategies > New strategy*, bind a skill, *Start paper trading*, then *AI Desk > Run analysis*.
A deterministic demo with a frozen clock (used by the browser tests): `uv run python scripts/e2e_server.py`.
Real services: set `HNYZON_LLM_PROVIDER=anthropic` and store the key under *Settings > Keys and tokens*; link a broker under *Settings > Broker accounts*.

Sign-in: the compose bundles default to `HNYZON_AUTH_MODE=local` (e-mail + password, optional authenticator app). On first start the server prints a one-time setup code (or use `HNYZON_SETUP_TOKEN`)
and the dashboard asks for it to create the owner account. Going live, managing people and deleting data need a session that used the authenticator app; real-money trading is also refused until the
terms and risk disclosure are accepted, a country is declared and the region is cleared (`docs/legal/`, `docs/security/`). For local development `HNYZON_AUTH_MODE=none` (the default outside containers) makes everyone the owner and is refused for `LIVE`.

Everything that must be green before a release: `uv run python scripts/dev.py release-gate` (lint, types, import contracts, tests, safety scenarios, 100% branches on the risk engine and executor,
agent evals, browser tests with accessibility checks, secret and claims scans, requirements traceability, dependency audit, performance budgets) prints a pass/fail table.

Docs: [requirements traceability](docs/TRACEABILITY.md), [safety matrix](docs/safety-matrix.md), [threat model](docs/security/threat-model.md), [performance](docs/performance.md), [Phase 1 runbook](docs/phase1-runbook.md),
[teaching notes](docs/teaching-notes.md), [architecture](docs/ARCHITECTURE.md), [config reference](docs/config-reference.md) (generated),
[ADRs](docs/adr), [Module 1 checklist](docs/module-1-checklist.md), [Module 2 checklist](docs/module-2-checklist.md),
[data contracts](docs/data-contracts.md), [webhooks](docs/webhooks.md), [trigger flow](docs/trigger-flow.md), [UI acceptance](docs/ui-acceptance.md), [notifications and ops](docs/notifications.md),
[backup and DR runbook](docs/runbook-dr.md), [API reference](docs/api-reference.md), [metrics](docs/metrics.md), [backtests](docs/backtest.md), [rules sandbox](docs/rules-sandbox.md).
