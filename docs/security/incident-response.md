# Incident response (engineering runbook)

The technical half of the PRD section 11 "incident response and user communication plan". The communication wording, legal duties to notify and
regulator contacts depend on the operator and the jurisdictions and need counsel; the structure below tells you what to collect and decide.

## Severity

| Level | Examples | First response time |
|---|---|---|
| **SEV1** | An order outside limits; unintended live trading; a leaked trading credential; cross-tenant data exposure; the audit chain reports a break | immediately |
| **SEV2** | Kill switch or reconciler not working; a broker adapter placing wrong orders in paper; secrets visible in logs; a job silently failing | within the hour |
| **SEV3** | A notification channel down; degraded model or data provider; slow decisions | same day |

## First ten minutes (any SEV1)

1. **Stop trading.** Dashboard kill switch (top bar), or `HNYZON_START_KILL_SWITCH_ENGAGED=true` and restart, or revoke the broker key at the broker (the vault entry can then be revoked with `Settings > Brokers > Remove`). The kill switch closes only positions tagged to this system and reports what failed - check `closed`, `failed` and `brokers_failed` and close the rest by hand at the broker.
2. **Preserve evidence.** Take a backup now (`uv run python scripts/backup.py`) before anything is changed; keep the logs. The journal and audit log are append-only, do not delete them.
3. **Check integrity.** `GET /api/v1/audit/verify` (the nightly job does this too). A break means rows were altered outside the application: treat as a compromise.
4. **Decide scope.** Which tenants, which accounts, which time window. Use `GET /api/v1/audit?limit=200` and the decision journal; `GET /api/v1/analytics/kpis` shows orders outside limits and kill-switch sweeps with failures.

## By incident type

| Incident | Contain | Recover | Follow up |
|---|---|---|---|
| Credential leaked | Revoke at the broker or provider first, then in the vault; rotate `HNYZON_SECRET_KEY` / KMS key (`EnvelopeVault.rotate` rewraps without decrypting) | Issue a new trade-only key; re-link the account | Find the leak with `scripts/scan_secrets.py` and the log search; add a regression test |
| Account takeover | Revoke the user's sessions (change role or delete user); lock-out; force MFA enrolment | Reset the password; review audit entries for that user id | Check that going live and key changes were not performed |
| Wrong or runaway orders | Kill switch; pause the strategy | Reconcile (`POST /api/v1/reconciliation/run`); close strays at the broker | Reproduce with the stored context hash and prompt version (`/decisions/{id}/replay`); add a safety scenario |
| Data exposure across tenants | Take the API offline; snapshot | Fix, re-run `backend/tests/safety` and `test_db_postgres.py` | Notify affected tenants as counsel advises |
| Provider outage (model, data, broker) | None needed: the system degrades closed (skip / block). Confirm with the overview safety banner | Wait or switch provider | Review budgets queued during the outage |
| Corrupt database | Stop the services | Restore: `docs/runbook-dr.md` (restore drill) | Post-mortem on the cause |

## Communicating

* Tell affected people what happened, what data or money was involved, what you did, and what they should do (rotate keys, check their broker account). Do not speculate; do not promise outcomes.
* Record each notification (who, when, what) next to the incident record.
* For the managed edition, publish status through the operator's status page (the application exposes `GET /api/v1/status` for it).

## After

Write the timeline, the root cause and the fix; add a test that fails without the fix (a safety scenario if it is a safety property); update
`docs/security/threat-model.md` if a boundary or assumption changed; drill the relevant runbook again.

## Drills (do these before launch, record the date and the result)

| Drill | How | Pass condition |
|---|---|---|
| Kill switch | Engage on a paper account with open positions | All closed within 10 s; new orders refused; release needs the typed word |
| Restore | `docs/runbook-dr.md` restore drill on a copy | Row counts and the audit chain verify |
| Credential revocation | Revoke a paper broker key and a webhook credential | Next call fails closed with a clear message |
| Broker outage | Stop the paper venue (`Fault.UNAVAILABLE_BEFORE_SEND`) | Orders blocked, no duplicates when it returns |
