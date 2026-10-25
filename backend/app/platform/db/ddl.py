"""Dialect-specific DDL used by migrations: RLS policies, append-only triggers, grants (ADR 0002).

Migrations must be FROZEN: each revision passes the explicit table names it created, so adding a
table later never changes what an old revision does. ``tenant_tables()`` (live metadata) is for tests.
"""

from __future__ import annotations

import os
from collections.abc import Sequence

from app.platform.db.models import TENANT_EXEMPT, Base

PG_FORBID_FN = """
CREATE OR REPLACE FUNCTION hnyzon_forbid_mutation() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'table % is append-only', TG_TABLE_NAME
    USING ERRCODE = 'integrity_constraint_violation';
END;
$$ LANGUAGE plpgsql;
"""

_TENANT_EXPR = "nullif(current_setting('app.tenant_id', true), '')::uuid"


def app_role() -> str:
    role = os.environ.get("HNYZON_APP_ROLE", "hnyzon_app")
    if not role.replace("_", "").isalnum():
        raise ValueError("invalid HNYZON_APP_ROLE")
    return role


def tenant_tables() -> list[str]:
    """Tables in the CURRENT metadata that carry tenant_id (tests/introspection only)."""
    return sorted(t for t in Base.metadata.tables if t not in TENANT_EXEMPT)


# ---- Postgres: building blocks ------------------------------------------------------------------
def pg_function_up() -> list[str]:
    return [PG_FORBID_FN]


def pg_rls_up(table: str, *, key_column: str = "tenant_id") -> list[str]:
    """Row-level security keyed on ``key_column`` (``id`` for the tenant table itself)."""
    return [
        f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY',
        f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY',
        f'CREATE POLICY tenant_isolation ON "{table}" '
        f"USING ({key_column} = {_TENANT_EXPR}) WITH CHECK ({key_column} = {_TENANT_EXPR})",
    ]


def pg_append_only_up(table: str) -> list[str]:
    return [
        f'CREATE TRIGGER trg_{table}_append_only BEFORE UPDATE OR DELETE ON "{table}" '
        "FOR EACH ROW EXECUTE FUNCTION hnyzon_forbid_mutation()",
        f'CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON "{table}" '
        "FOR EACH STATEMENT EXECUTE FUNCTION hnyzon_forbid_mutation()",
    ]


def pg_grants_up(
    *,
    select_insert_all_tables: bool = False,
    update_delete: Sequence[str] = (),
    select_insert: Sequence[str] = (),
    revoke_insert: Sequence[str] = (),
) -> list[str]:
    """Least-privilege grants for the runtime role (skipped when the role does not exist)."""
    role = app_role()
    lines = [f"    EXECUTE 'GRANT USAGE ON SCHEMA public TO {role}';"]
    if select_insert_all_tables:
        lines.append(
            f"    EXECUTE 'GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA public TO {role}';"
        )
    if select_insert:
        names = ", ".join(f'"{t}"' for t in select_insert)
        lines.append(f"    EXECUTE 'GRANT SELECT, INSERT ON {names} TO {role}';")
    if update_delete:
        names = ", ".join(f'"{t}"' for t in update_delete)
        lines.append(f"    EXECUTE 'GRANT UPDATE, DELETE ON {names} TO {role}';")
    lines.extend(f"    EXECUTE 'REVOKE INSERT ON \"{t}\" FROM {role}';" for t in revoke_insert)
    body = "\n".join(lines)
    # role is validated alphanumeric by app_role(); table names are our own literals
    return [
        f"DO $$\nBEGIN\n  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN\n"  # noqa: S608
        f"{body}\n  END IF;\nEND\n$$;"
    ]


def pg_revoke_mutation_up(tables: Sequence[str]) -> list[str]:
    """Take UPDATE/DELETE away from the runtime role (used when a table becomes append-only after revision 0001)."""
    role = app_role()
    names = ", ".join(f'"{t}"' for t in tables)
    body = f"    EXECUTE 'REVOKE UPDATE, DELETE ON {names} FROM {role}';"
    # role is validated alphanumeric by app_role(); table names are our own literals
    return [
        f"DO $$\nBEGIN\n  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN\n"  # noqa: S608
        f"{body}\n  END IF;\nEND\n$$;"
    ]


def pg_grant_delete_up(tables: Sequence[str]) -> list[str]:
    """DELETE only (no UPDATE) for tables the retention job prunes but the application must not edit."""
    role = app_role()
    names = ", ".join(f'"{t}"' for t in tables)
    # role is validated alphanumeric by app_role(); table names are our own literals
    return [
        f"DO $$\nBEGIN\n  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN\n"  # noqa: S608
        f"    EXECUTE 'GRANT DELETE ON {names} TO {role}';\n  END IF;\nEND\n$$;"
    ]


def pg_table_down(table: str, *, append_only: bool) -> list[str]:
    stmts = []
    if append_only:
        stmts += [
            f'DROP TRIGGER IF EXISTS trg_{table}_append_only ON "{table}"',
            f'DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON "{table}"',
        ]
    stmts.append(f'DROP POLICY IF EXISTS tenant_isolation ON "{table}"')
    return stmts


def pg_function_down() -> list[str]:
    return ["DROP FUNCTION IF EXISTS hnyzon_forbid_mutation()"]


# ---- SQLite -------------------------------------------------------------------------------------
def sqlite_append_only_up(table: str) -> list[str]:
    return [
        f'CREATE TRIGGER trg_{table}_no_{op.lower()} BEFORE {op} ON "{table}" '
        f"BEGIN SELECT RAISE(ABORT, 'table {table} is append-only'); END"
        for op in ("UPDATE", "DELETE")
    ]


def sqlite_append_only_down(table: str) -> list[str]:
    return [f"DROP TRIGGER IF EXISTS trg_{table}_no_{op}" for op in ("update", "delete")]


# ---- Revision 0001 (frozen snapshot of the Module 1 schema) -------------------------------------
M1_TENANT_TABLES = (
    "agent_report", "app_user", "audit_log", "baseline_result", "broker_account", "decision",
    "fill", "llm_usage", "order_event", "order_intent", "orders", "outcome", "risk_decision",
    "skill", "skill_version", "strategy", "strategy_skill", "trigger_event",
)  # fmt: skip
M1_APPEND_ONLY = (
    "decision", "agent_report", "risk_decision", "order_intent", "orders", "order_event", "fill",
    "audit_log",
)  # fmt: skip
M1_MUTABLE = (
    "tenant", "app_user", "broker_account", "strategy", "skill", "skill_version", "strategy_skill",
    "trigger_event", "outcome", "baseline_result", "llm_usage",
)  # fmt: skip


def revision_0001_postgres_up() -> list[str]:
    stmts = pg_function_up()
    for table in M1_TENANT_TABLES:
        stmts += pg_rls_up(table)
    stmts += pg_rls_up("tenant", key_column="id")
    for table in M1_APPEND_ONLY:
        stmts += pg_append_only_up(table)
    stmts += pg_grants_up(
        select_insert_all_tables=True, update_delete=M1_MUTABLE, revoke_insert=("instrument",)
    )
    return stmts


def revision_0001_postgres_down() -> list[str]:
    stmts: list[str] = []
    for table in M1_APPEND_ONLY:
        stmts += pg_table_down(table, append_only=True)
    for table in [*M1_TENANT_TABLES, "tenant"]:
        if table not in M1_APPEND_ONLY:
            stmts += pg_table_down(table, append_only=False)
    return stmts + pg_function_down()


def revision_0001_sqlite_up() -> list[str]:
    return [s for t in M1_APPEND_ONLY for s in sqlite_append_only_up(t)]


def revision_0001_sqlite_down() -> list[str]:
    return [s for t in M1_APPEND_ONLY for s in sqlite_append_only_down(t)]
