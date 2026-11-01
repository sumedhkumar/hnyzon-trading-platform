# API reference

Generated from the application (`scripts/gen_docs.py`). Full request/response schemas: `frontend/openapi.json` (OpenAPI 3.1).

Mutating calls take a JSON body (even an empty `{}`); unknown fields are rejected with 422. There is no CORS: a page on another origin cannot call this API from a browser.

## account

| Method | Path | What it does |
|---|---|---|
| POST | `/api/v1/admin/impersonate` | Impersonate |
| POST | `/api/v1/auth/login` | Login |
| POST | `/api/v1/auth/logout` | Logout |
| GET | `/api/v1/auth/me` | Me |
| POST | `/api/v1/auth/mfa/begin` | Start enrolling an authenticator app. The secret is shown once; MFA is not active until a code from the app is confirmed. |
| POST | `/api/v1/auth/mfa/confirm` | Mfa Confirm |
| POST | `/api/v1/auth/setup` | Create the first (owner) account. Needs the one-time setup code printed in the server log or set as HNYZON_SETUP_TOKEN. |
| GET | `/api/v1/auth/status` | Tells the login screen what to show; reveals nothing about accounts beyond whether the first one exists. |
| GET | `/api/v1/impersonation` | Grants |
| POST | `/api/v1/impersonation/grant` | Grant Access |
| POST | `/api/v1/impersonation/{grant_id}/revoke` | Revoke Access |
| GET | `/api/v1/users` | Users |
| POST | `/api/v1/users` | Add User |
| DELETE | `/api/v1/users/{user_id}` | Remove User |
| POST | `/api/v1/users/{user_id}/role` | Change Role |

## analytics

| Method | Path | What it does |
|---|---|---|
| GET | `/api/v1/analytics/ab` | Ab |
| GET | `/api/v1/analytics/calibration` | Calibration |
| GET | `/api/v1/analytics/caveats` | Text the UI must show next to any backtest/replay result (FR-M9-08) and any net-of-cost figure (FR-M9-04). |
| GET | `/api/v1/analytics/costs` | Costs |
| GET | `/api/v1/analytics/equity` | Equity |
| GET | `/api/v1/analytics/export.csv` | Export Csv |
| GET | `/api/v1/analytics/journal-health` | Journal Health |
| GET | `/api/v1/analytics/kpis` | The PRD section 9 KPIs and the Phase 1 exit criteria, from stored data (scripts/kpi_report.py prints the same). |
| GET | `/api/v1/analytics/metrics` | Metrics |

## decisions

| Method | Path | What it does |
|---|---|---|
| GET | `/api/v1/decisions` | List Decisions |
| GET | `/api/v1/decisions/{decision_id}` | Decision Detail |
| POST | `/api/v1/decisions/{decision_id}/confirm` | Confirm Decision |
| POST | `/api/v1/decisions/{decision_id}/reject` | Reject Decision |
| GET | `/api/v1/decisions/{decision_id}/replay` | The replay drawer (FR-M10-08): each stage with the data it saw and what it produced, in order. |

## governance

| Method | Path | What it does |
|---|---|---|
| GET | `/api/v1/admin/overview` | Tenant status and health for the operator: no trading data, no secrets. |
| POST | `/api/v1/admin/plan` | Set Plan |
| POST | `/api/v1/billing/webhooks/{provider}` | Signed provider callbacks (no login). A change of plan happens only for a correctly signed event naming a known tenant and plan. |
| GET | `/api/v1/compliance` | Compliance Status |
| POST | `/api/v1/compliance/accept` | Accept Document |
| GET | `/api/v1/compliance/documents/{document}` | Document Text |
| POST | `/api/v1/compliance/jurisdiction` | Declare Jurisdiction |
| POST | `/api/v1/compliance/override` | Operator clearance of a venue for this tenant, with the written reference that justifies it. |
| GET | `/api/v1/onboarding` | What a new installation still needs, in the order a careful person would do it. Real-money trading is never a step: it stays off. |
| POST | `/api/v1/privacy/erase` | Permanently delete the account's data, including the append-only journal and audit log. Needs MFA and the typed tenant name. |
| GET | `/api/v1/privacy/export` | Everything stored for this account as one JSON file (credentials and tokens are never included). |
| GET | `/api/v1/usage` | Usage |

## live

| Method | Path | What it does |
|---|---|---|
| GET | `/api/v1/approvals/{token}` | Shows what the link would do and a button. Opening it (or a chat app previewing it) changes nothing. |
| POST | `/api/v1/approvals/{token}` | Approval Act |
| GET | `/api/v1/chart/{instrument}/{timeframe}` | Chart |
| GET | `/api/v1/events` | Server-sent events: ``progress`` (agent stages), ``decision``, ``order``, ``kill_switch``, ``service``, ``job``, ``notification``. |

## market-context

| Method | Path | What it does |
|---|---|---|
| GET | `/api/v1/news` | Market headlines across gold, FX, macro and India, newest first. ``health`` says whether to trust them. |
| GET | `/api/v1/news/calendar` | This week's economic calendar. Filters only change what is listed; the blackout flag always looks at every event. |
| GET | `/api/v1/news/critical` | Only what matters right now, for the Overview ticker: high-impact releases around now and critical headlines. |

## misc

| Method | Path | What it does |
|---|---|---|
| GET | `/health` | Liveness only: the process is up. Dependencies are reported by /ready. |
| GET | `/metrics` | Metrics |
| GET | `/ready` | Ready |

## research

| Method | Path | What it does |
|---|---|---|
| GET | `/api/v1/backtests` | List Backtests |
| POST | `/api/v1/backtests` | Start Backtest |
| GET | `/api/v1/backtests/caveats` | Backtest Caveats |
| GET | `/api/v1/backtests/{run_id}` | Get Backtest |
| GET | `/api/v1/reviews` | List Reviews |
| POST | `/api/v1/reviews/run` | Run Review |

## settings

| Method | Path | What it does |
|---|---|---|
| GET | `/api/v1/audit` | Recent Audit |
| GET | `/api/v1/audit/verify` | Verify Audit |
| GET | `/api/v1/jobs` | Jobs |
| POST | `/api/v1/jobs/{name}/run` | Run Job |
| GET | `/api/v1/services` | Services |
| GET | `/api/v1/settings/brokers` | List Brokers |
| POST | `/api/v1/settings/brokers` | Verify and link a broker account. Secrets go straight to the vault; a failed verification leaves nothing behind. |
| DELETE | `/api/v1/settings/brokers/{key}` | Unlink |
| GET | `/api/v1/settings/limits` | Get Limits |
| PUT | `/api/v1/settings/limits` | Tightening applies immediately; loosening is queued behind the cooling-off period. The response says which happened. |
| GET | `/api/v1/settings/notifications` | Notification Settings |
| POST | `/api/v1/settings/notifications/test` | Send a harmless test message through every configured channel so a broken one shows up before it matters. |
| PUT | `/api/v1/settings/notifications/{event}` | Set Notification |
| POST | `/api/v1/settings/push-subscriptions` | Subscribe Push |
| GET | `/api/v1/settings/secrets` | List Secrets |
| DELETE | `/api/v1/settings/secrets/{name}` | Delete Secret |
| PUT | `/api/v1/settings/secrets/{name}` | Put Secret |
| GET | `/api/v1/status` | Status-page stub (FR-M12-08): no tenant data, safe to expose. |

## setup

| Method | Path | What it does |
|---|---|---|
| GET | `/api/v1/connectivity` | One small read for the header badge: TradingView, MT5 and which source feeds the charts. |
| POST | `/api/v1/setup/start` | Apply the default risk limits and a starter strategy (only where none exist yet), routed to the linked MT5 account. |
| GET | `/api/v1/setup/status` | Setup Status |
| DELETE | `/api/v1/setup/tradingview` | Disconnect Tradingview |
| POST | `/api/v1/setup/tradingview/connect` | Connect Tradingview |
| POST | `/api/v1/setup/tradingview/skip` | Skip Tradingview |

## strategies

| Method | Path | What it does |
|---|---|---|
| GET | `/api/v1/rules` | List Rules |
| POST | `/api/v1/rules` | Add Rule |
| POST | `/api/v1/rules/build` | The no-code builder: a validated spec becomes rule source (nothing is saved until you add it). |
| POST | `/api/v1/rules/check` | Check Rule |
| POST | `/api/v1/rules/test` | Run a rule once against the strategy's current verified snapshot, in the sandbox. Signals nothing, trades nothing. |
| GET | `/api/v1/skills` | List Skills |
| POST | `/api/v1/skills` | Create Skill |
| POST | `/api/v1/skills/lint` | Lint + security-scan a draft without saving it (the editor calls this as you type). |
| GET | `/api/v1/skills/proposals` | Pending Proposals |
| POST | `/api/v1/skills/proposals/{proposal_id}/approve` | Approve Proposal |
| POST | `/api/v1/skills/proposals/{proposal_id}/reject` | Reject Proposal |
| POST | `/api/v1/skills/seed-library` | Seed Library |
| GET | `/api/v1/skills/{slug}` | Skill Detail |
| POST | `/api/v1/skills/{slug}/rollback` | Rollback Skill |
| POST | `/api/v1/skills/{slug}/test` | Show exactly which sections of this skill each agent would have received for a past signal (no model is called, nothing is saved). |
| POST | `/api/v1/skills/{slug}/versions` | Add Skill Version |
| GET | `/api/v1/strategies` | List Strategies |
| POST | `/api/v1/strategies` | Create Strategy |
| GET | `/api/v1/strategies/{strategy_id}` | Strategy Detail |
| PATCH | `/api/v1/strategies/{strategy_id}` | Patch Strategy |
| POST | `/api/v1/strategies/{strategy_id}/auto-mode` | Auto Mode |
| POST | `/api/v1/strategies/{strategy_id}/skills` | Bind Skill |
| DELETE | `/api/v1/strategies/{strategy_id}/skills/{slug}` | Unbind Skill |
| POST | `/api/v1/strategies/{strategy_id}/state` | Change State |

## trading

| Method | Path | What it does |
|---|---|---|
| GET | `/api/v1/kill-switch` | Kill Switch State |
| POST | `/api/v1/kill-switch/engage` | Engage first (new entries stop instantly), then close ONLY positions this platform opened. Reports every position. |
| POST | `/api/v1/kill-switch/release` | Release Kill Switch |
| GET | `/api/v1/orders` | Orders |
| GET | `/api/v1/overview` | Overview |
| GET | `/api/v1/positions` | Positions |
| POST | `/api/v1/positions/{position_id}/close` | Close Position |
| POST | `/api/v1/positions/{position_id}/reduce` | Reduce Position |
| POST | `/api/v1/positions/{position_id}/stops` | Modify Stops |
| GET | `/api/v1/reconciliation` | Reconciliation |
| POST | `/api/v1/reconciliation/run` | Reconcile Now |

## triggers

| Method | Path | What it does |
|---|---|---|
| GET | `/api/v1/triggers` | List Triggers |
| POST | `/api/v1/triggers` | Manual Trigger |
| GET | `/api/v1/triggers/stream` | SSE of status changes. Resume with ``Last-Event-ID`` (header or ``last_event_id`` query). |
| GET | `/api/v1/triggers/{trigger_id}` | Trigger Detail |
| GET | `/api/v1/webhook-credentials` | List Creds |
| POST | `/api/v1/webhook-credentials` | Create Cred |
| DELETE | `/api/v1/webhook-credentials/{credential_id}` | Revoke Cred |
| POST | `/api/v1/webhook-credentials/{credential_id}/rotate` | Rotate Cred |
| POST | `/api/v1/webhooks/{credential_id}` | Webhook |

## v1

| Method | Path | What it does |
|---|---|---|
| GET | `/api/v1/meta` | Drives the PAPER/DEMO/LIVE badge shown on every screen (FR-M10-07). |
| GET | `/api/v1/tenant` | The tenant this request is scoped to (proves the scoped-session dependency end to end). |
