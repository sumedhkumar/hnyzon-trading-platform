# Backup, restore and disaster-recovery runbook (FR-M12-07)

What must survive a disaster: **the database** (decisions, journal, positions, audit log, skills, settings) and **the vault file +
`HNYZON_SECRET_KEY`** (broker/LLM/Telegram secrets). The market-data cache and the LLM response cache are rebuildable.
Never store the secret key next to the backups.

## Targets
| | Self-hosted default |
|---|---|
| RPO (data you can lose) | 24 h (nightly backup job); lower by shortening the job interval |
| RTO (time to be trading-safe again) | 1 h, because the system comes back with **the kill switch engaged** (see step 5) |
| Retention | newest 14 backups kept (`prune`), copy one weekly off-site |

## Taking backups
* Automatic: the scheduled job `backup` (daily 02:00 UTC) calls `app.platform.backup.backup` into `HNYZON_BACKUP_DIR` and prunes old files.
* Manual: `uv run python scripts/backup.py backup --dir ./backups [--encrypt-key $KEY]`.
* SQLite uses the engine's online backup API (consistent while the app runs). Postgres uses `pg_dump --format=custom` and needs the
  PostgreSQL client tools on `PATH`; credentials go through `PG*` environment variables, never the command line.
* Every backup has a `.manifest.json` (size, SHA-256, schema revision, source without password). `verify` re-hashes it.
* Off-site copies should be **encrypted** (`--encrypt-key`, a Fernet key kept in your password manager) - a backup holds all
  tenant data, including trade history.

## The restore drill (do it monthly; it is also a CI test)
```
uv run python scripts/backup.py drill --workdir ./drill
```
It backs up the live SQLite file, restores into a scratch file, compares the row count of **every** table, verifies **every tenant's
audit hash chain** and prints PASS/FAIL. For Postgres run the manual drill below.

## Recovery procedure
1. **Stop trading first.** Stop the API/worker containers (`dev.py down`). Do not restore underneath a running app.
2. **Find the newest good backup** and verify it: `scripts/backup.py verify <file>`. A mismatch means corrupted/tampered - take the previous one.
3. **Restore**
   * SQLite: `scripts/backup.py restore <file> --to ./data/hnyzon.sqlite3 [--decrypt-key $KEY]` (refuses to overwrite; move the damaged file aside first).
   * Postgres: create an empty database, then `pg_restore --no-owner --dbname=hnyzon <file>`; run `alembic upgrade head` (a no-op if the
     backup is current). Re-create the app role grants with the migration if the database is new (`hnyzon_app`, RLS stays enabled).
4. **Restore the vault file** and set `HNYZON_SECRET_KEY` to the same key. Without it every broker/LLM key must be re-entered.
5. **Start with the kill switch engaged.** Set `HNYZON_START_KILL_SWITCH_ENGAGED=true` (or engage via `POST /api/v1/kill-switch` right after
   boot). Reconcile BEFORE trading: the app compares venue positions/orders with the database and lists every mismatch.
6. **Reconcile.** Open *Positions and Orders*, review each mismatch (positions that exist at the venue but not in the journal are shown
   as `manual/untracked` and are never touched by the app). Resolve, then run *Reconcile now* until it reports clean.
7. **Verify the audit chain** (`Settings > Integrity` or `GET /api/v1/audit/verify`). If it is broken, treat it as a security incident.
8. **Release the kill switch** (typed confirmation), start in PAPER/shadow for one session, then resume.

## What can go wrong
| Situation | What to do |
|---|---|
| Restore is older than the last trades | Positions opened after the backup exist at the venue only. Reconcile shows them as untracked; close or adopt them manually. Outcomes for trades closed after the backup are re-created by *Outcome sync* from venue history. |
| Lost `HNYZON_SECRET_KEY` | Vault entries are unrecoverable by design. Revoke the old broker keys at the venues, create new trade-only keys, link them again. |
| Database corrupted, backups missing | Start fresh. Skills live as text in `skills/` and the starter library re-seeds; strategies and limits must be recreated; the journal is gone. |
| Venue outage during recovery | Stay in kill-switch-engaged; the app does not retry orders on unknown outcomes (it looks them up by client id). |

## Drill log
Record each drill (date, backup file, PASS/FAIL, time taken, problems) in `docs/dr-drills.md`. A drill that was never run is not a backup.
