-- ==============================================================================
-- SUPERSEDED PROPOSAL — DO NOT APPLY.
-- Implemented as the canonical sequence 0053 (report_workflow, indexes, audit,
-- grants), 0054 (private identity schema), and 0055 (chain persistence subset
-- of 0040). Kept for history only; applying it would duplicate 0053 objects.
-- ==============================================================================
-- ==============================================================================
-- INCOGNITO 0052 (PROPOSAL — review before applying; NOT applied anywhere)
--
-- Read-only Supabase reconciliation proposal for the canonical persistence schema
-- audited on 2026-12-21 against:
--   * backend/migrations/0050_supabase_persistence.sql (verification-only)
--   * backend/migrations/0051_report_workflow.sql (proposed, not applied live)
--   * backend/app/core/supabase_repo.py
--   * backend/app/core/supabase_audit.py
--   * backend/app/repositories/identity.py
--
-- DESIGN RULES
--   * Additive only. This file creates no DROP statements and does not change
--     or weaken any existing RLS policy, bucket privacy, or table grant.
--   * Existing canonical tables and their columns/constraints are left intact.
--     Only missing FK-covering indexes, an append-only audit guard, and new
--     tables are added.
--   * New tables enable RLS and create NO policies (deny-by-default for
--     anon/authenticated); only the backend's service_role receives DML grants.
--     The backend authorizes every request before using its server key.
--   * Statements are idempotent where practical (`if not exists`, explicit
--     idempotent `enable row level security`, `revoke`/`grant`, and DO blocks
--     checking pg_trigger). This makes the file safe to re-run after review.
--
-- DEPLOYMENT PREREQUISITES
--   1. Review and approval by the schema owner before applying.
--   2. Take a database backup/snapshot first.
--   3. Run as the table owner / migration role (live tables are owned by
--      `postgres`), not as `anon`, `authenticated`, or the application key.
--   4. `report_workflow` is also defined in 0051. This file uses
--      `create table if not exists`, so it is a no-op if 0051 was already
--      applied; it additionally ensures the service_role DML grant exists.
--   5. The audited live canonical tables reported 0 rows in list_tables and
--      only primary-key/unique indexes. On a populated project, schedule the
--      index creation in a low-traffic window or create the indexes manually
--      with CREATE INDEX CONCURRENTLY outside a transaction.
--   6. After applying, re-run the read-only verification in 0050 and inspect
--      the Supabase security/performance advisors again.
--   7. Do not apply this file from the audit session; the audit was read-only.
-- ==============================================================================

-- ==============================================================================
-- PART A — report_workflow: the one table SupabaseRepository needs but live lacks
-- ==============================================================================
-- Why this table is required:
--   SupabaseRepository.save_report() writes the canonical `reports` row and then
--   upserts `report_workflow` (report_id, lifecycle_stage, token_hash,
--   state_ciphertext, updated_at). SupabaseRepository.load() reads the same table
--   to recover the exact submitted payload, reporter token hash, committee,
--   investigator, nullifiers, resolution, reflection, and evidence names.
--   Live has no public.report_workflow, so saving a report fails after the
--   reports upsert and loading skips reports without workflow state.
--
-- Column rationale (all fields are read or written by SupabaseRepository):
--   report_id        PK and FK to reports(id). One workflow row per report.
--                    ON DELETE RESTRICT prevents deleting a report while its
--                    only durable workflow/reporter credential still exists.
--   lifecycle_stage  Finer application lifecycle stage. Constrained to the
--                    exact values mapped by REPORT_STATUS in supabase_repo.py.
--   token_hash       SHA-256 hex of the reporter's case token. The token itself
--                    is never stored; the app compares hashes.
--   state_ciphertext AES-256-GCM ciphertext of the workflow JSON produced by
--                    SupabaseRepository; opaque to SQL.
--   updated_at       Last workflow write timestamp; app supplies it on upsert,
--                    default now() protects direct inserts.
--
-- Constraints/indexes:
--   * Primary key report_id also provides the lookup index for load().
--   * FK to reports(id) preserves referential integrity.
--   * CHECKs mirror the app's allowed lifecycle stages and 64-hex token hash.
--   * No extra index is needed because report_id is the PK.
--
-- RLS/policy:
--   * RLS enabled and no policies: anon/authenticated cannot read or write.
--   * Explicit revoke removes any default privileges for anon/authenticated.
--   * Explicit DML grant to service_role is required because the migration
--     owner's default privileges may not include SELECT/INSERT/UPDATE/DELETE.
--   * No policy is added; the server key bypasses RLS after server-side auth.
-- ==============================================================================
create table if not exists public.report_workflow (
    report_id        uuid primary key references public.reports(id) on delete restrict,
    lifecycle_stage  text not null check (lifecycle_stage in (
                         'submitted', 'committee_assigned', 'under_challenge', 'investigating',
                         'witness_quorum_active', 'resolved', 'closed')),
    token_hash       text not null check (token_hash ~ '^[0-9a-f]{64}$'),
    state_ciphertext text not null,
    updated_at       timestamptz not null default now()
);

alter table public.report_workflow enable row level security;
revoke all on table public.report_workflow from anon, authenticated;
grant select, insert, update, delete on table public.report_workflow to service_role;

-- ==============================================================================
-- PART B — missing FK-covering indexes on existing canonical tables
-- ==============================================================================
-- Live has only primary-key/unique indexes. The Supabase performance advisor
-- flagged these six foreign keys as uncovered. These indexes are additive,
-- non-unique, and do not alter constraints or query semantics.
--
-- Notes:
--   * incident_correlations(report_id_a, report_id_b) is already UNIQUE, whose
--     leading column covers report_id_a; only report_id_b needs a new index.
--   * investigation_messages uses (report_id, created_at) so the same index
--     covers the FK and supports per-report chronological reads; load() orders
--     by created_at globally, so this is still an additive performance aid.
--   * audit_events(report_id) supports FK checks and future per-report audit
--     reads. It does not change the existing append-only trigger proposal.
--   * Index names are prefixed with their table and use IF NOT EXISTS.
-- ==============================================================================
create index if not exists evidence_items_report_id_idx
    on public.evidence_items (report_id);

create index if not exists committee_challenges_report_id_idx
    on public.committee_challenges (report_id);

create index if not exists witness_invitations_report_id_idx
    on public.witness_invitations (report_id);

create index if not exists investigation_messages_report_id_created_at_idx
    on public.investigation_messages (report_id, created_at);

create index if not exists audit_events_report_id_idx
    on public.audit_events (report_id);

create index if not exists incident_correlations_report_id_b_idx
    on public.incident_correlations (report_id_b);

-- ==============================================================================
-- PART C — audit_events append-only guard (additive hardening)
-- ==============================================================================
-- Observed mismatch: supabase_audit.py states the service role has no UPDATE on
-- audit_events, but live grants give service_role UPDATE/DELETE/TRUNCATE and
-- there are no non-internal triggers on public.audit_events. 0050 describes
-- audit_events as canonical append-only audit storage. This part adds a trigger
-- function and two triggers without dropping or rewriting any existing object.
--
-- Function:
--   Raises an exception for any row UPDATE/DELETE and any TRUNCATE on
--   audit_events. It is SECURITY INVOKER (default) and only raises; it grants
--   no privileges and reads no data.
-- Triggers:
--   audit_events_append_only  BEFORE UPDATE OR DELETE, FOR EACH ROW.
--   audit_events_no_truncate  BEFORE TRUNCATE, FOR EACH STATEMENT.
--   The DO blocks check pg_trigger first, so re-running is idempotent and no
--   `drop trigger` is needed.
-- Compatibility:
--   SupabaseAuditRepository only INSERTs and SELECTs audit_events. It never
--   updates or deletes. If an owner-level maintenance procedure ever needs to
--   bypass the guard, that requires an explicit owner/superuser change-control
--   action; the application service_role cannot drop or disable these triggers.
-- ==============================================================================
create or replace function public.audit_events_append_only()
returns trigger
language plpgsql
as $$
begin
    raise exception '% is append-only', tg_table_name;
end
$$;

do $$
begin
    if not exists (
        select 1
        from pg_trigger
        where tgrelid = 'public.audit_events'::regclass
          and tgname = 'audit_events_append_only'
          and not tgisinternal
    ) then
        create trigger audit_events_append_only
            before update or delete on public.audit_events
            for each row execute function public.audit_events_append_only();
    end if;

    if not exists (
        select 1
        from pg_trigger
        where tgrelid = 'public.audit_events'::regclass
          and tgname = 'audit_events_no_truncate'
          and not tgisinternal
    ) then
        create trigger audit_events_no_truncate
            before truncate on public.audit_events
            for each statement execute function public.audit_events_append_only();
    end if;
end
$$;

-- ==============================================================================
-- PART D — proposed staff/identity and invitation persistence (open decisions)
-- ==============================================================================
-- These tables are additive proposals for the two open decisions:
--   (a) persist staff identities, staff invitations, and enrollment grants
--       instead of keeping them only in InMemoryIdentityRepository; and
--   (b) bind a staff invitation to the invitee's verified Supabase Auth `sub`.
--
-- No application code is changed by this migration. Existing in-memory/dev
-- behavior remains untouched until a database-backed IdentityRepository is
-- implemented and reviewed.
--
-- Shared security design:
--   * Only SHA-256 token hashes are stored; no plaintext invitation/enrollment
--     tokens or secrets.
--   * Staff names/titles/departments/emails are PII, so anon/authenticated have
--     no table grants and RLS is enabled with no policies.
--   * Only service_role gets DML grants; the backend authorizes HR/admin
--     operations before using its server key.
--   * New-table RLS is explicit even though the project's ensure_rls event
--     trigger also auto-enables RLS on new public tables.
--   * There are no FKs to auth.users: Supabase Auth users are managed in the
--     auth schema and an invitee may not have an Auth user until acceptance.
--     `staff_identities.auth_subject` is the verified `sub` value (text, unique),
--     which also accommodates development-only tokens whose `sub` is not a UUID.
--
-- Decision (b) binding model:
--   * staff_identities.auth_subject is NOT NULL and UNIQUE: a provisioned staff
--     account is always bound to one verified Supabase Auth subject. This is the
--     authoritative lookup key used by resolve_staff (claims["sub"]); the old
--     `subject = body.staff_id` shortcut is not used by this schema.
--   * staff_invitations.bound_auth_subject is optional. If HR knows the invitee's
--     Supabase Auth sub at invitation time, it can be recorded and must match
--     the verified JWT sub at acceptance.
--   * staff_invitations.invited_email is optional. If supplied, onboarding should
--     also compare it with a verified email claim (application logic) before
--     consuming the invitation.
--   * staff_invitations.used_by_auth_subject is required whenever used_at is set
--     (CHECK enforces both null or both non-null). The onboarding endpoint must
--     verify the Bearer JWT first and write claims["sub"] here; it must never
--     trust a request body subject or role. The role comes from the invitation
--     row, not from the invitee.
--   * If bound_auth_subject is present and the invitation is used, the CHECK
--     requires used_by_auth_subject = bound_auth_subject.
--   * Staff identity row creation happens on successful acceptance, so an
--     invitation intentionally has no FK to staff_identities; staff_id is the
--     target identifier copied from the invitation into the new staff row.
-- ==============================================================================

-- staff_identities:
--   staff_id       Stable application staff id (e.g. usr_...); PK, 1..64 chars.
--   auth_subject   Verified Supabase Auth JWT `sub`; NOT NULL UNIQUE, 1..200
--                  chars. This replaces the old untrusted subject=staff_id path.
--   name           Display name; NOT NULL, 1..120 chars.
--   role           One of STAFF_ROLES from identity.py; CHECK prevents
--                  self-assigned/unknown roles at the database boundary.
--   title          Job title; NOT NULL default '', <=160 chars.
--   department     Department; NOT NULL default '', <=160 chars.
--   created_at     Creation timestamp, default now().
--   updated_at     Last profile update timestamp, default now(); app updates.
create table if not exists public.staff_identities (
    staff_id     text primary key check (char_length(btrim(staff_id)) between 1 and 64),
    auth_subject text not null unique check (char_length(btrim(auth_subject)) between 1 and 200),
    name         text not null check (char_length(btrim(name)) between 1 and 120),
    role         text not null check (role in (
                     'hr_reviewer', 'assigned_investigator', 'committee_member',
                     'independent_reviewer', 'administrator')),
    title        text not null default '' check (char_length(title) <= 160),
    department   text not null default '' check (char_length(department) <= 160),
    created_at   timestamptz not null default now(),
    updated_at   timestamptz not null default now()
);

-- staff_invitations:
--   invitation_id          Application invitation id (e.g. INV-...); PK, 1..64.
--   token_hash             SHA-256 hex of the single-use invitation token;
--                          NOT NULL UNIQUE, exactly 64 lowercase hex chars.
--   staff_id               Target staff id to provision; NOT NULL, 1..64 chars.
--                          Indexed for lookup/audit; not an FK because the
--                          staff_identities row is created on acceptance.
--   name/title/department  Invitation profile snapshot copied to staff_identities
--                          on acceptance (same bounds as staff_identities).
--   role                   Inviter-selected staff role snapshot; CHECK uses the
--                          same STAFF_ROLES allow-list. The invitee cannot choose
--                          a role, and onboarding copies this value only.
--   invited_email          Optional email used for an additional verified-email
--                          match at acceptance; length checked when present.
--   bound_auth_subject     Optional pre-bound Supabase Auth sub supplied by HR.
--                          If set, acceptance must present the same verified sub.
--   created_at/expires_at  Validity window; CHECK expires_at > created_at.
--   used_at                Consumption timestamp; NULL until accepted.
--   used_by_auth_subject   Verified JWT sub that consumed the invitation. CHECK
--                          ties it to used_at and to bound_auth_subject when set.
--   Constraints enforce: token hash format, role allow-list, validity window,
--   consumed/used-by pairing, and optional pre-bound subject equality.
--   Index on staff_id is additive and non-unique (re-invites are possible).
create table if not exists public.staff_invitations (
    invitation_id          text primary key check (char_length(btrim(invitation_id)) between 1 and 64),
    token_hash             text not null unique check (token_hash ~ '^[0-9a-f]{64}$'),
    staff_id               text not null check (char_length(btrim(staff_id)) between 1 and 64),
    name                   text not null check (char_length(btrim(name)) between 1 and 120),
    role                   text not null check (role in (
                               'hr_reviewer', 'assigned_investigator', 'committee_member',
                               'independent_reviewer', 'administrator')),
    title                  text not null default '' check (char_length(title) <= 160),
    department             text not null default '' check (char_length(department) <= 160),
    invited_email          text check (invited_email is null or char_length(btrim(invited_email)) between 3 and 320),
    bound_auth_subject     text check (bound_auth_subject is null or char_length(btrim(bound_auth_subject)) between 1 and 200),
    created_at             timestamptz not null default now(),
    expires_at             timestamptz not null,
    used_at                timestamptz,
    used_by_auth_subject   text check (used_by_auth_subject is null or char_length(btrim(used_by_auth_subject)) between 1 and 200),
    check (expires_at > created_at),
    check ((used_at is null) = (used_by_auth_subject is null)),
    check (bound_auth_subject is null
           or used_by_auth_subject is null
           or bound_auth_subject = used_by_auth_subject)
);

create index if not exists staff_invitations_staff_id_idx
    on public.staff_invitations (staff_id);

-- enrollment_grants:
--   grant_id      Application grant id (e.g. ENR-...); PK, 1..64 chars.
--   token_hash    SHA-256 hex of the single-use employee enrollment code;
--                 NOT NULL UNIQUE, exactly 64 lowercase hex chars.
--   employee_ref  Opaque employee reference supplied by HR; NOT NULL, 1..64.
--   role          Fixed 'employee' role; CHECK prevents granting staff roles via
--                 an enrollment code. Matches EnrollmentGrantRecord default.
--   created_at/expires_at  Validity window; CHECK expires_at > created_at.
--   used_at       Consumption timestamp; NULL until used.
--   Index on employee_ref supports lookup/audit without enforcing uniqueness
--   (multiple grants may exist for the same employee reference).
create table if not exists public.enrollment_grants (
    grant_id     text primary key check (char_length(btrim(grant_id)) between 1 and 64),
    token_hash   text not null unique check (token_hash ~ '^[0-9a-f]{64}$'),
    employee_ref text not null check (char_length(btrim(employee_ref)) between 1 and 64),
    role         text not null default 'employee' check (role = 'employee'),
    created_at   timestamptz not null default now(),
    expires_at   timestamptz not null,
    used_at      timestamptz,
    check (expires_at > created_at)
);

create index if not exists enrollment_grants_employee_ref_idx
    on public.enrollment_grants (employee_ref);

-- RLS and grants for the three proposed identity tables:
--   RLS enabled, no policies: deny anon/authenticated by default.
--   Revoke all default privileges from anon/authenticated.
--   Grant only DML needed by a server-side IdentityRepository to service_role.
--   No policy is created and no existing policy is changed.
alter table public.staff_identities enable row level security;
alter table public.staff_invitations enable row level security;
alter table public.enrollment_grants enable row level security;

revoke all on table public.staff_identities from anon, authenticated;
revoke all on table public.staff_invitations from anon, authenticated;
revoke all on table public.enrollment_grants from anon, authenticated;

grant select, insert, update, delete on table public.staff_identities to service_role;
grant select, insert, update, delete on table public.staff_invitations to service_role;
grant select, insert, update, delete on table public.enrollment_grants to service_role;

-- ==============================================================================
-- END OF PROPOSAL 0052
-- ==============================================================================
