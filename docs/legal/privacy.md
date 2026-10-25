# Privacy notice

**Version 2026-10-01 - DRAFT FOR COUNSEL.** Describes what the software actually stores so counsel can write the final notice; **not legal advice**. Keep in step with `DOCUMENTS["privacy"]` in `backend/app/platform/compliance.py`.

## What is stored

| Data | Where | Why | How long |
|---|---|---|---|
| E-mail, password hash (scrypt), optional TOTP secret | `app_user` | sign-in | until the account is deleted |
| Sessions (hash of the token only) | `auth_session` | stay signed in | 12 hours; expired rows pruned after 30 days |
| Strategies, skills, rules, triggers, decisions, orders, fills, outcomes | trading tables | the product | until erasure (evidence tables are append-only) |
| Prompt contexts (what the AI saw) | archive folder, by hash | reproducibility | until erasure |
| Audit log (actor is an opaque user id, never an e-mail) | `audit_log` | accountability | until erasure |
| Notification delivery log | `notification_log` | diagnose failed alerts | 90 days |
| Broker and API secrets | the key vault (envelope-encrypted), **not** the database | trading | until revoked or erased |

## What is not stored or sent

Passwords, broker secrets and bearer tokens never appear in logs, API responses, prompts or exports. Before text is sent to an AI provider, API keys, bearer tokens and account numbers are removed.

## Your rights in the product

* **Export:** Settings > Privacy downloads everything stored for the account as one JSON file (credentials excluded).
* **Erasure:** Settings > Privacy deletes the account and every row it owns, including the append-only evidence tables, the archived prompt contexts and the vault entries, and writes a receipt that contains no personal data. It requires a second factor and the typed account name, and an operator-controlled database connection.
* **No sale of data.** User data is not sold.

*Lawful bases, processors, international transfer and the data-processing terms for AI providers are open questions (PRD section 12, item 8) for counsel.*
