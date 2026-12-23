"""Read-only live PostgreSQL catalog assertions for the verified security model.

These tests use DATABASE_URL strictly in a read-only transaction and do not write
rows. They check the security properties documented in docs/db-reconciliation.md
and docs/db-review-response.md against the live project.
"""
from __future__ import annotations

from tests.integration.live_support import LiveContext, readonly_connection

PUBLIC_TABLES = (
    "reports", "report_workflow", "evidence_items", "committee_challenges",
    "witness_invitations", "investigation_messages", "audit_events",
    "incident_correlations", "zk_members", "zk_nullifiers", "audit_checkpoints", "zk_invites",
)
PRIVATE_TABLES = ("staff_identities", "staff_invitations", "enrollment_grants")
RPC_NAMES = (
    "append_audit_event", "save_report_atomic", "resolve_staff_identity", "get_staff_identity",
    "save_staff_identity", "set_staff_disabled", "create_staff_invitation",
    "revoke_staff_invitation", "accept_staff_invitation", "create_enrollment_grant",
    "consume_enrollment_grant", "append_audit_event_guarded",
)
TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN")


def _has_table_priv(conn, role: str, table: str, privilege: str) -> bool:
    return bool(conn.execute(
        "select has_table_privilege(%s::name, %s::text, %s::text)", (role, table, privilege)
    ).fetchone()[0])


def test_live_catalog_rls_policies_and_table_privileges(live: LiveContext):
    with readonly_connection() as conn:
        for schema, tables in (("public", PUBLIC_TABLES), ("incognito_private", PRIVATE_TABLES)):
            rows = conn.execute(
                "select c.relname, c.relrowsecurity from pg_class c "
                "join pg_namespace n on n.oid = c.relnamespace "
                "where n.nspname = %s and c.relkind in ('r','p')", (schema,)
            ).fetchall()
            found = {name: bool(rls) for name, rls in rows}
            for table in tables:
                assert found.get(table) is True, f"{schema}.{table} missing or RLS disabled"

        # No row-level policies on application tables or Storage objects.
        policy_count = conn.execute(
            "select count(*) from pg_policies "
            "where schemaname in ('public','incognito_private','storage')"
        ).fetchone()[0]
        assert int(policy_count) == 0

        # API client roles cannot directly touch any application table.
        app_tables = [f"public.{t}" for t in PUBLIC_TABLES] + \
                     [f"incognito_private.{t}" for t in PRIVATE_TABLES]
        for role in ("anon", "authenticated"):
            for table in app_tables:
                for privilege in TABLE_PRIVILEGES:
                    assert not _has_table_priv(conn, role, table, privilege), \
                        f"{role} unexpectedly has {privilege} on {table}"

        # service_role has no direct access to private/chain tables.
        for role in ("service_role", "anon", "authenticated"):
            for table in (f"incognito_private.{t}" for t in PRIVATE_TABLES):
                for privilege in TABLE_PRIVILEGES:
                    assert not _has_table_priv(conn, role, table, privilege), \
                        f"{role} unexpectedly has {privilege} on {table}"
            for table in ("public.zk_members", "public.zk_nullifiers"):
                for privilege in TABLE_PRIVILEGES:
                    assert not _has_table_priv(conn, role, table, privilege), \
                        f"{role} unexpectedly has {privilege} on {table}"

        # Audit events are INSERT/SELECT only for service_role; no mutation privileges.
        assert _has_table_priv(conn, "service_role", "public.audit_events", "SELECT")
        assert _has_table_priv(conn, "service_role", "public.audit_events", "INSERT")
        for privilege in ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN"):
            assert not _has_table_priv(conn, "service_role", "public.audit_events", privilege)

        # New additive tables receive only the explicit service_role grants they need.
        for privilege in ("SELECT", "INSERT"):
            assert _has_table_priv(conn, "service_role", "public.audit_checkpoints", privilege)
        for privilege in ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN"):
            assert not _has_table_priv(conn, "service_role", "public.audit_checkpoints", privilege)
        for privilege in ("SELECT", "INSERT", "DELETE"):
            assert _has_table_priv(conn, "service_role", "public.zk_invites", privilege)
        for privilege in ("UPDATE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN"):
            assert not _has_table_priv(conn, "service_role", "public.zk_invites", privilege)

        # No mutation-adjacent privileges on canonical tables.
        canonical = PUBLIC_TABLES[:8]
        for table in canonical:
            qualified = f"public.{table}"
            for privilege in ("TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN"):
                assert not _has_table_priv(conn, "service_role", qualified, privilege), \
                    f"service_role unexpectedly has {privilege} on {qualified}"

        # incognito_private schema is not exposed to API/service roles.
        for role in ("anon", "authenticated", "service_role"):
            for privilege in ("USAGE", "CREATE"):
                assert not bool(conn.execute(
                    "select has_schema_privilege(%s::name, 'incognito_private'::text, %s::text)", (role, privilege)
                ).fetchone()[0]), f"{role} unexpectedly has {privilege} on incognito_private"


def test_live_catalog_rpc_security_and_triggers(live: LiveContext):
    with readonly_connection() as conn:
        rows = conn.execute(
            "select p.proname::text, p.prosecdef, p.proconfig, "
            "exists (select 1 from aclexplode(p.proacl) a where a.grantee = 0 and a.privilege_type = 'EXECUTE'), "
            "has_function_privilege('anon'::name, p.oid, 'EXECUTE'), "
            "has_function_privilege('authenticated'::name, p.oid, 'EXECUTE'), "
            "has_function_privilege('service_role'::name, p.oid, 'EXECUTE') "
            "from pg_proc p join pg_namespace n on n.oid = p.pronamespace "
            "where n.nspname = 'public' and p.proname::text = any(%s::text[])", (list(RPC_NAMES),)
        ).fetchall()
        by_name = {row[0]: row[1:] for row in rows}
        assert set(by_name) == set(RPC_NAMES), f"missing RPC(s): {sorted(set(RPC_NAMES) - set(by_name))}"
        for name, (secdef, config, public_exec, anon_exec, auth_exec, svc_exec) in by_name.items():
            assert secdef is True, f"{name} is not SECURITY DEFINER"
            assert any(str(item).replace(" ", "") == "search_path=pg_catalog" for item in (config or [])), \
                f"{name} does not pin search_path=pg_catalog: {config!r}"
            assert public_exec is False, f"PUBLIC can execute {name}"
            assert anon_exec is False, f"anon can execute {name}"
            assert auth_exec is False, f"authenticated can execute {name}"
            assert svc_exec is True, f"service_role cannot execute {name}"

        triggers = conn.execute(
            "select tgname, tgenabled from pg_trigger "
            "where tgrelid = 'public.audit_events'::regclass and not tgisinternal "
            "order by tgname"
        ).fetchall()
        assert [(name, enabled) for name, enabled in triggers] == [
            ("audit_events_append_only", "O"),
            ("audit_events_no_truncate", "O"),
        ]


def test_live_storage_bucket_metadata_is_private(live: LiveContext):
    with readonly_connection() as conn:
        row = conn.execute(
            "select public, file_size_limit, allowed_mime_types "
            "from storage.buckets where id = %s", (live.config.bucket,)
        ).fetchone()
    assert row is not None, f"bucket {live.config.bucket} not found"
    public, limit, mime_types = row
    assert public is False
    assert int(limit) == 10 * 1024 * 1024
    assert set(mime_types or []) == {"image/jpeg", "image/png", "application/pdf", "text/plain"}
