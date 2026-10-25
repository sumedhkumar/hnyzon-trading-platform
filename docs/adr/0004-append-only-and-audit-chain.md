# ADR 0004: Append-only records and a hash-chained audit log

* Status: accepted
* Decision:
  * `decision, agent_report, risk_decision, order_intent, orders, order_event, fill, audit_log` reject
    UPDATE/DELETE (and TRUNCATE on Postgres) through DB triggers; on Postgres the app role also has
    the UPDATE/DELETE privilege revoked. Order state changes are new `order_event` rows; the
    current state is the highest `seq`.
  * `audit_log` rows carry `seq` (per tenant, unique) and `hash = sha256(prev_hash + canonical_json(row))`.
    `AuditLog.verify()` recomputes the chain and returns the first broken sequence number
    (alteration, deletion, reorder). Writers serialise with `pg_advisory_xact_lock` on Postgres and
    retry on the `unique(tenant_id, seq)` conflict on every backend (`audit.append`).
* Honest limit: a database superuser can disable triggers and rewrite history, but the chain makes
  that detectable, which is the goal (tamper-evident, not tamper-proof). Anchoring the latest hash
  externally is a Phase 3 hardening item (see HANDOFF).
