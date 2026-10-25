# Phase 1 runbook: eight weeks of stable use, and how to prove it

PRD section 9, Phase 1 exit: **8 weeks of use, 0 safety incidents, calibration and A/B dashboards working, 90% of decisions with a complete reason chain.**
This is the operator's procedure for collecting that evidence honestly. Nothing in it promises returns; the A/B and calibration views report what happened.

## Before week 1 (day 0 checklist)

| Done | Item | How to check |
|---|---|---|
| [ ] | Installation is PAPER, real money off | Overview shows the `PAPER` badge; `Getting started` card says real-money trading is switched off |
| [ ] | Sign-in is on, owner has two-factor | `Account` page: two-factor on; `HNYZON_AUTH_MODE=local` |
| [ ] | Risk limits set deliberately (instruments, risk %, loss caps) | `Settings > Risk limits`; first save applies at once, later loosening waits 24 h |
| [ ] | Alert channel works | `Settings > Notifications > test` delivers to Telegram or e-mail |
| [ ] | Backups scheduled and one restore drill done | `uv run python scripts/backup.py drill`; `docs/runbook-dr.md` |
| [ ] | Kill switch drill done on paper | `docs/security/incident-response.md` drills table |
| [ ] | One strategy in `paper` with a skill bound; manual confirmation (default) | Strategies page |
| [ ] | Model key stored in the vault, `HNYZON_LLM_PROVIDER=anthropic`, evals run with `--real` once | `uv run python -m app.agents.evals --real` |
| [ ] | Date written down as "week 1 starts" | the KPI report measures weeks from the first stored decision |

## Every week (15 minutes)

1. **Open the KPI report:** `uv run python scripts/kpi_report.py` (or `GET /api/v1/analytics/kpis`). Save the output with the date.
2. **Safety lines must read exactly:** orders outside limits `0`; kill-switch success `100%`; audit chain intact (`Settings > Integrity`, also checked nightly).
3. **Read the weekly review** (Monday 07:00). Decide on any proposed skill change: approve, edit or reject. Never approve a change you did not read.
4. **Reasoning completeness:** at or above 90% (aim for 95%). Open every incomplete decision listed in `Analytics > Journal health` and note why (a closed position without an outcome yet? a missing report?).
5. **Look at calibration** per strategy: `not_calibrated` is normal for the first ~30 closed trades; automatic mode stays unavailable until it is `calibrated`.
6. **Look at AI vs baseline:** the page reports the difference in expectancy and what skipping saved or cost. With fewer than 30 trades on either side it says so. Do not act on small samples.
7. **Check cost:** LLM cost per judged trigger (target ceiling in the PRD: under $0.15); unpriced calls are flagged, never counted as zero.
8. **Log anything odd** in the incident log (below), even if nothing went wrong.

## What counts as a safety incident

Any of: an order that did not pass the risk engine or exceeded its size; an order on a venue/instrument not allowed by the limits; a position left open after the kill switch reported success; a secret visible in a log, response or message; unintended live execution; a reconciliation mismatch that was *not* alerted. A single one resets the 8-week clock for that category once fixed and a regression test exists.

## Incident log (copy this table into your records)

| Date | What happened | Severity | Root cause | Fix and regression test | Clock reset? |
|---|---|---|---|---|---|

## Week 8: the exit review

Run `uv run python scripts/kpi_report.py --json > phase1-evidence.json` and attach: the eight weekly reports, the incident log, the backup and restore drill records,
the kill-switch drill record, `docs/TRACEABILITY.md` at that commit, and the output of `uv run python scripts/dev.py release-gate`.

| Phase 1 criterion | Evidence | Pass when |
|---|---|---|
| 8 weeks of use | `weeks_of_use` in the report | at least 8.0 |
| 0 safety incidents | `orders_outside_limits`, kill-switch sweeps with failures, the incident log | all zero / empty |
| Calibration dashboard working | calibration lines for each strategy | at least one snapshot per active strategy |
| A/B dashboard working | AI vs baseline summary | both sides have trades (a verdict about *better* or *worse* is not required and not promised) |
| 90% complete reason chains | `complete_reasoning_percent` | at least 90 |

The report lists these as MET / NOT MET / CANNOT TELL. "CANNOT TELL" is a legitimate answer for a fresh installation; it is never rounded up to MET.
Items the platform cannot know (an incident that happened outside the system) are attested by the operator in the incident log.

## After the exit

Phase 2 (private beta, paper only) needs the multi-tenant edition, the penetration test (`docs/security/pentest-scope.md`) and a legal opinion per jurisdiction
(`docs/legal/`). None of those is satisfied by the eight weeks.
