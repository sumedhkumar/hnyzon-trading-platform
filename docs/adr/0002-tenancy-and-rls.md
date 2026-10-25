# ADR 0002: Tenancy via `tenant_id` + Postgres RLS + ORM guard

* Status: accepted
* Context: FR-M11-02 requires tenant isolation enforced by row-level security; the self-host edition
  must also run on SQLite with tenancy collapsed to one tenant (FR-M11-12).
* Decision:
  1. `tenant_id NOT NULL` on every table except `tenant` (policy on `id`) and the shared reference
     table `instrument` (read-only to the app role).
  2. Postgres: `ENABLE` + `FORCE ROW LEVEL SECURITY`; policy
     `tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid` for USING and WITH CHECK.
     The context is set per transaction with `set_config('app.tenant_id', ..., true)` (SET LOCAL
     semantics). No context => `NULL` => zero rows.
  3. The runtime connects as `hnyzon_app`: not owner, not superuser, `NOBYPASSRLS`
     (asserted by a test). Migrations run as the owner via `HNYZON_MIGRATION_DATABASE_URL`.
  4. An ORM-level guard (`app/platform/db/session.py`) injects `tenant_id == <session tenant>` into
     every SELECT/UPDATE/DELETE and rejects cross-tenant writes on both backends. A scoped session
     with no tenant raises `TenantContextError`.
* Pitfall found and fixed during implementation: criteria built with `lambda` in
  `with_loader_criteria` are cached by code object and leaked the first tenant's id into later
  queries. Use plain SQL expressions (regression test:
  `test_tenant_criteria_not_cached_across_tenants`).
* Consequences: Postgres is the only backend with database-enforced isolation; SQLite relies on the
  ORM guard and is single-tenant by configuration. Raw SQL bypasses the ORM guard, so raw-SQL RLS
  tests exist for Postgres.
