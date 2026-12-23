-- ==============================================================================
-- INCOGNITO 0053: canonical reconciliation, part 1
--   * public.report_workflow (one canonical definition; supersedes 0051/0052)
--   * six missing FK-covering indexes
--   * append-only audit_events + chain-fork protection + atomic append RPC
--   * least-privilege grants / default privileges
--
-- Applied through the supported Supabase migration mechanism, which records it
-- in supabase_migrations.schema_migrations. Do not edit that schema manually.
-- 0051_report_workflow.sql and 0052_supabase_reconciliation_proposal.sql are
-- historical proposals only and must not be applied. 0054 adds the private
-- identity schema; 0055 adds the chain-owned membership/nullifier tables.
--
-- Additive only: no DROP/TRUNCATE/DELETE, no rewrite of existing rows, RLS is
-- never disabled, no existing policy is changed (there are none), no public
-- Storage access is created. Every assertion at the end rolls the whole
-- migration back if an intended object or privilege is missing.
-- ==============================================================================

set local lock_timeout = '10s';
set local statement_timeout = '120s';

-- ------------------------------------------------------------------------------
-- Part A - public.report_workflow
-- ------------------------------------------------------------------------------
-- Columns are exactly those read/written by app/core/supabase_repo.py:
--   report_id        PK/FK -> reports(id); one workflow row per report.
--   lifecycle_stage  workflow stage (matches REPORT_STATUS keys in the repo).
--   token_hash       SHA-256 lowercase hex of the reporter's case token.
--   state_ciphertext AES-256-GCM ciphertext of the workflow JSON.
--   updated_at       last workflow write.
-- ON DELETE RESTRICT keeps a report from disappearing while its only durable
-- reporter credential and workflow state still exist.
create table if not exists public.report_workflow (
    report_id        uuid primary key references public.reports(id) on delete restrict,
    lifecycle_stage  text not null check (lifecycle_stage in (
                         'submitted', 'committee_assigned', 'under_challenge', 'investigating',
                         'witness_quorum_active', 'resolved', 'closed')),
    token_hash       text not null check (token_hash ~ '^[0-9a-f]{64}$'),
    state_ciphertext text not null,
    updated_at       timestamptz not null default now()
);

-- If the table already existed, verify it is compatible rather than silently
-- accepting a different structure (the failure mode 0051/0052 created).
do $$
declare
    missing text := '';
begin
    if to_regclass('public.report_workflow') is null then
        raise exception '0053: public.report_workflow was not created';
    end if;
    if not exists (select 1 from information_schema.columns
                   where table_schema = 'public' and table_name = 'report_workflow'
                     and column_name = 'report_id' and data_type = 'uuid') then
        missing := missing || ' report_id:uuid';
    end if;
    if not exists (select 1 from information_schema.columns
                   where table_schema = 'public' and table_name = 'report_workflow'
                     and column_name = 'lifecycle_stage' and data_type = 'text' and is_nullable = 'NO') then
        missing := missing || ' lifecycle_stage:text-not-null';
    end if;
    if not exists (select 1 from information_schema.columns
                   where table_schema = 'public' and table_name = 'report_workflow'
                     and column_name = 'token_hash' and data_type = 'text' and is_nullable = 'NO') then
        missing := missing || ' token_hash:text-not-null';
    end if;
    if not exists (select 1 from information_schema.columns
                   where table_schema = 'public' and table_name = 'report_workflow'
                     and column_name = 'state_ciphertext' and data_type = 'text' and is_nullable = 'NO') then
        missing := missing || ' state_ciphertext:text-not-null';
    end if;
    if not exists (select 1 from information_schema.columns
                   where table_schema = 'public' and table_name = 'report_workflow'
                     and column_name = 'updated_at' and data_type = 'timestamp with time zone') then
        missing := missing || ' updated_at:timestamptz';
    end if;
    if not exists (select 1 from pg_constraint
                   where conrelid = 'public.report_workflow'::regclass
                     and contype = 'f' and confrelid = 'public.reports'::regclass) then
        missing := missing || ' fk:reports';
    end if;
    if missing <> '' then
        raise exception '0053: public.report_workflow is incompatible:%', missing;
    end if;
end
$$;

create unique index if not exists report_workflow_token_hash_key
    on public.report_workflow (token_hash);

-- Locked down: backend uses the service key, clients have no access at all.
alter table public.report_workflow enable row level security;
revoke all on table public.report_workflow from public, anon, authenticated, service_role;
grant select, insert, update on table public.report_workflow to service_role;

-- ------------------------------------------------------------------------------
-- Part B - FK-covering indexes (performance advisor)
-- ------------------------------------------------------------------------------
-- incident_correlations(report_id_a) is already the leading column of the
-- existing UNIQUE(report_id_a, report_id_b) index, so only report_id_b is added.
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

-- ------------------------------------------------------------------------------
-- Part C - append-only audit_events and fork-safe hash chain
-- ------------------------------------------------------------------------------
-- Writers audited: app/core/supabase_audit.py append() and save_anchor() and
-- the legacy PostgresAuditRepository. All are INSERT-only; save_anchor writes a
-- separate event_type='chain_anchor' row rather than updating covered events.
-- No upsert/update path is used for audit_events.

create or replace function public.audit_events_append_only()
returns trigger
language plpgsql
security invoker
set search_path = pg_catalog
as $$
begin
    raise exception '% is append-only', tg_table_name using errcode = 'P0001';
end
$$;
revoke all on function public.audit_events_append_only() from public, anon, authenticated;

do $$
begin
    if not exists (select 1 from pg_trigger
                   where tgrelid = 'public.audit_events'::regclass
                     and tgname = 'audit_events_append_only' and not tgisinternal) then
        create trigger audit_events_append_only
            before update or delete on public.audit_events
            for each row execute function public.audit_events_append_only();
    end if;
    if not exists (select 1 from pg_trigger
                   where tgrelid = 'public.audit_events'::regclass
                     and tgname = 'audit_events_no_truncate' and not tgisinternal) then
        create trigger audit_events_no_truncate
            before truncate on public.audit_events
            for each statement execute function public.audit_events_append_only();
    end if;
end
$$;

-- Privilege layer: a row trigger cannot see TRUNCATE, so TRUNCATE is revoked too.
revoke update, delete, truncate, references, trigger, maintain
    on table public.audit_events from service_role;
grant select, insert on table public.audit_events to service_role;

-- Fork protection. A linear chain has at most one event per predecessor and
-- one event per sequence position; one row per event_hash makes retries
-- idempotent. chain_anchor rows are excluded: an anchor records the covered
-- head as both previous_hash and event_hash, and the next normal event legally
-- reuses that head as its previous_hash.
-- The sequence expression uses the verified text representation
-- metadata->>'seq' (no unsafe cast in the index expression).
create unique index if not exists audit_events_report_prev_hash_key
    on public.audit_events (report_id, previous_hash)
    where event_type <> 'chain_anchor' and previous_hash is not null;
create unique index if not exists audit_events_report_seq_key
    on public.audit_events (report_id, (metadata ->> 'seq'))
    where event_type <> 'chain_anchor' and metadata ? 'seq';
create unique index if not exists audit_events_report_event_hash_key
    on public.audit_events (report_id, event_hash)
    where event_type <> 'chain_anchor';

-- Format checks added NOT VALID so an unexpected legacy row cannot block the
-- migration; validated immediately while the table is clean.
do $$
begin
    if not exists (select 1 from pg_constraint
                   where conrelid = 'public.audit_events'::regclass
                     and conname = 'audit_events_event_hash_format') then
        alter table public.audit_events
            add constraint audit_events_event_hash_format
            check (event_hash ~ '^0x[0-9a-f]{64}$') not valid;
    end if;
    if not exists (select 1 from pg_constraint
                   where conrelid = 'public.audit_events'::regclass
                     and conname = 'audit_events_previous_hash_format') then
        alter table public.audit_events
            add constraint audit_events_previous_hash_format
            check (previous_hash is null or previous_hash ~ '^0x[0-9a-f]{64}$') not valid;
    end if;
end
$$;
do $$
begin
    if not exists (select 1 from public.audit_events where event_hash !~ '^0x[0-9a-f]{64}$') then
        alter table public.audit_events validate constraint audit_events_event_hash_format;
    end if;
    if not exists (select 1 from public.audit_events
                   where previous_hash is not null and previous_hash !~ '^0x[0-9a-f]{64}$') then
        alter table public.audit_events validate constraint audit_events_previous_hash_format;
    end if;
end
$$;

-- Transactional append: one advisory lock per report serialises writers, the
-- next sequence and previous hash are checked against the current DB head, and
-- an already-stored event returns its id instead of writing a second row.
create or replace function public.append_audit_event(
    p_report_id uuid,
    p_event_type text,
    p_actor_role text,
    p_metadata jsonb,
    p_previous_hash text,
    p_event_hash text,
    p_blockchain_tx_hash text default null
) returns uuid
language plpgsql
security definer
set search_path = pg_catalog
as $$
declare
    v_id uuid;
    v_seq bigint;
    v_head text;
    v_new_seq bigint;
    v_genesis constant text := '0x' || repeat('0', 64);
begin
    if p_report_id is null or p_event_type is null or p_actor_role is null or p_event_hash is null then
        raise exception 'audit_event_invalid' using errcode = 'P0001';
    end if;

    perform pg_advisory_xact_lock(hashtextextended(p_report_id::text, 0));

    -- Idempotent retry of an already-stored event.
    select e.id into v_id
      from public.audit_events e
     where e.report_id = p_report_id
       and e.event_type = p_event_type
       and e.event_hash = p_event_hash
     limit 1;
    if v_id is not null then
        return v_id;
    end if;

    if p_event_type <> 'chain_anchor' then
        if p_metadata is null or not (p_metadata ? 'seq')
           or (p_metadata ->> 'seq') !~ '^[0-9]+$' then
            raise exception 'audit_sequence_invalid' using errcode = 'P0001';
        end if;
        v_new_seq := (p_metadata ->> 'seq')::bigint;

        select (e.metadata ->> 'seq')::bigint, e.event_hash
          into v_seq, v_head
          from public.audit_events e
         where e.report_id = p_report_id
           and e.event_type <> 'chain_anchor'
           and e.metadata ? 'seq'
           and (e.metadata ->> 'seq') ~ '^[0-9]+$'
         order by (e.metadata ->> 'seq')::bigint desc
         limit 1;

        if found then
            if v_new_seq <> v_seq + 1 then
                raise exception 'audit_sequence_conflict' using errcode = 'P0001';
            end if;
            if p_previous_hash is distinct from v_head then
                raise exception 'audit_chain_conflict' using errcode = 'P0001';
            end if;
        else
            if v_new_seq <> 1 then
                raise exception 'audit_sequence_conflict' using errcode = 'P0001';
            end if;
            if p_previous_hash is distinct from v_genesis then
                raise exception 'audit_chain_conflict' using errcode = 'P0001';
            end if;
        end if;
    end if;

    insert into public.audit_events
        (report_id, event_type, actor_role, metadata, previous_hash, event_hash, blockchain_tx_hash)
    values
        (p_report_id, p_event_type, p_actor_role, coalesce(p_metadata, '{}'::jsonb),
         p_previous_hash, p_event_hash, p_blockchain_tx_hash)
    returning id into v_id;
    return v_id;
exception
    when unique_violation then
        -- Lost a race with an identical concurrent append: return the stored row.
        select e.id into v_id
          from public.audit_events e
         where e.report_id = p_report_id
           and e.event_type = p_event_type
           and e.event_hash = p_event_hash
         limit 1;
        if v_id is null then
            raise;
        end if;
        return v_id;
end
$$;
revoke all on function public.append_audit_event(uuid, text, text, jsonb, text, text, text)
    from public, anon, authenticated;
grant execute on function public.append_audit_event(uuid, text, text, jsonb, text, text, text)
    to service_role;

-- Transactional report + workflow save: one RPC call writes both rows or neither,
-- so a report can never exist without its workflow row (and reporter token hash).
create or replace function public.save_report_atomic(
    p_report_id uuid,
    p_public_reference text,
    p_category text,
    p_summary_ciphertext text,
    p_description_ciphertext text,
    p_severity text,
    p_status text,
    p_lifecycle_stage text,
    p_token_hash text,
    p_state_ciphertext text
) returns void
language plpgsql
security definer
set search_path = pg_catalog
as $$
begin
    if p_report_id is null or p_public_reference is null or p_token_hash is null then
        raise exception 'report_invalid' using errcode = 'P0001';
    end if;
    insert into public.reports
        (id, public_reference, category, summary_ciphertext, description_ciphertext, severity, status, updated_at)
    values
        (p_report_id, p_public_reference, p_category, p_summary_ciphertext, p_description_ciphertext,
         p_severity, p_status, now())
    on conflict (id) do update set
        public_reference = excluded.public_reference,
        category = excluded.category,
        summary_ciphertext = excluded.summary_ciphertext,
        description_ciphertext = excluded.description_ciphertext,
        severity = excluded.severity,
        status = excluded.status,
        updated_at = excluded.updated_at;

    insert into public.report_workflow
        (report_id, lifecycle_stage, token_hash, state_ciphertext, updated_at)
    values
        (p_report_id, p_lifecycle_stage, p_token_hash, p_state_ciphertext, now())
    on conflict (report_id) do update set
        lifecycle_stage = excluded.lifecycle_stage,
        token_hash = excluded.token_hash,
        state_ciphertext = excluded.state_ciphertext,
        updated_at = excluded.updated_at;
end
$$;
revoke all on function public.save_report_atomic(
    uuid, text, text, text, text, text, text, text, text, text) from public, anon, authenticated;
grant execute on function public.save_report_atomic(
    uuid, text, text, text, text, text, text, text, text, text) to service_role;

-- ------------------------------------------------------------------------------
-- Part D - least privilege for canonical tables and future objects
-- ------------------------------------------------------------------------------
-- The backend needs only DML on the canonical tables. MAINTAIN/REFERENCES/
-- TRIGGER/TRUNCATE are not needed by service_role and are removed.
revoke maintain, references, trigger, truncate
    on table public.reports, public.evidence_items, public.committee_challenges,
               public.witness_invitations, public.investigation_messages,
               public.incident_correlations
    from service_role;
-- anon/authenticated have no canonical-table access at all.
revoke all on table public.reports, public.evidence_items, public.committee_challenges,
                      public.witness_invitations, public.investigation_messages,
                      public.audit_events, public.incident_correlations, public.report_workflow
    from public, anon, authenticated;

-- Future objects created by the migration role must not inherit broad client
-- privileges. Defaults owned by supabase_admin cannot be altered by postgres;
-- that remains a documented manual follow-up.
alter default privileges for role postgres in schema public
    revoke all on tables from anon, authenticated;
alter default privileges for role postgres in schema public
    revoke maintain, references, trigger, truncate on tables from service_role;
alter default privileges for role postgres in schema public
    revoke all on sequences from anon, authenticated;
alter default privileges for role postgres in schema public
    revoke execute on functions from public, anon, authenticated;

-- rls_auto_enable() is an existing Supabase platform event-trigger helper. It
-- already pins search_path=pg_catalog and only enables RLS on new public
-- tables. EXECUTE grants are intentionally left intact: event triggers are not
-- directly callable by clients and revoking EXECUTE could break future DDL, so
-- this migration does not alter its execution behaviour.

-- ------------------------------------------------------------------------------
-- Part E - post-migration metadata assertions (any miss rolls everything back)
-- ------------------------------------------------------------------------------
do $$
declare
    missing text := '';
begin
    if to_regclass('public.report_workflow') is null then missing := missing || ' table:report_workflow'; end if;

    if not exists (select 1 from pg_indexes where schemaname = 'public' and indexname = 'report_workflow_token_hash_key') then
        missing := missing || ' index:report_workflow_token_hash_key'; end if;
    if not exists (select 1 from pg_indexes where schemaname = 'public' and indexname = 'evidence_items_report_id_idx') then
        missing := missing || ' index:evidence_items_report_id_idx'; end if;
    if not exists (select 1 from pg_indexes where schemaname = 'public' and indexname = 'committee_challenges_report_id_idx') then
        missing := missing || ' index:committee_challenges_report_id_idx'; end if;
    if not exists (select 1 from pg_indexes where schemaname = 'public' and indexname = 'witness_invitations_report_id_idx') then
        missing := missing || ' index:witness_invitations_report_id_idx'; end if;
    if not exists (select 1 from pg_indexes where schemaname = 'public' and indexname = 'investigation_messages_report_id_created_at_idx') then
        missing := missing || ' index:investigation_messages_report_id_created_at_idx'; end if;
    if not exists (select 1 from pg_indexes where schemaname = 'public' and indexname = 'audit_events_report_id_idx') then
        missing := missing || ' index:audit_events_report_id_idx'; end if;
    if not exists (select 1 from pg_indexes where schemaname = 'public' and indexname = 'incident_correlations_report_id_b_idx') then
        missing := missing || ' index:incident_correlations_report_id_b_idx'; end if;
    if not exists (select 1 from pg_indexes where schemaname = 'public' and indexname = 'audit_events_report_prev_hash_key') then
        missing := missing || ' index:audit_events_report_prev_hash_key'; end if;
    if not exists (select 1 from pg_indexes where schemaname = 'public' and indexname = 'audit_events_report_seq_key') then
        missing := missing || ' index:audit_events_report_seq_key'; end if;
    if not exists (select 1 from pg_indexes where schemaname = 'public' and indexname = 'audit_events_report_event_hash_key') then
        missing := missing || ' index:audit_events_report_event_hash_key'; end if;

    if not exists (select 1 from pg_trigger where tgrelid = 'public.audit_events'::regclass
                     and tgname = 'audit_events_append_only' and not tgisinternal) then
        missing := missing || ' trigger:audit_events_append_only'; end if;
    if not exists (select 1 from pg_trigger where tgrelid = 'public.audit_events'::regclass
                     and tgname = 'audit_events_no_truncate' and not tgisinternal) then
        missing := missing || ' trigger:audit_events_no_truncate'; end if;

    if not (select relrowsecurity from pg_class where oid = 'public.report_workflow'::regclass) then
        missing := missing || ' rls:report_workflow'; end if;

    if has_table_privilege('service_role', 'public.audit_events', 'UPDATE') then
        missing := missing || ' privilege:audit_events_update'; end if;
    if has_table_privilege('service_role', 'public.audit_events', 'DELETE') then
        missing := missing || ' privilege:audit_events_delete'; end if;
    if has_table_privilege('service_role', 'public.audit_events', 'TRUNCATE') then
        missing := missing || ' privilege:audit_events_truncate'; end if;
    if not has_table_privilege('service_role', 'public.audit_events', 'INSERT') then
        missing := missing || ' privilege:audit_events_insert_missing'; end if;
    if not has_table_privilege('service_role', 'public.audit_events', 'SELECT') then
        missing := missing || ' privilege:audit_events_select_missing'; end if;
    if has_table_privilege('service_role', 'public.reports', 'TRUNCATE') then
        missing := missing || ' privilege:reports_truncate'; end if;
    if has_table_privilege('anon', 'public.reports', 'SELECT') then
        missing := missing || ' privilege:anon_reports_select'; end if;
    if has_table_privilege('authenticated', 'public.reports', 'SELECT') then
        missing := missing || ' privilege:authenticated_reports_select'; end if;
    if has_table_privilege('anon', 'public.report_workflow', 'SELECT') then
        missing := missing || ' privilege:anon_report_workflow_select'; end if;

    if has_function_privilege('anon', 'public.append_audit_event(uuid,text,text,jsonb,text,text,text)', 'EXECUTE') then
        missing := missing || ' privilege:anon_append_audit_event'; end if;
    if has_function_privilege('authenticated', 'public.append_audit_event(uuid,text,text,jsonb,text,text,text)', 'EXECUTE') then
        missing := missing || ' privilege:authenticated_append_audit_event'; end if;
    if not has_function_privilege('service_role', 'public.append_audit_event(uuid,text,text,jsonb,text,text,text)', 'EXECUTE') then
        missing := missing || ' privilege:service_append_audit_event_missing'; end if;
    if has_function_privilege('anon', 'public.save_report_atomic(uuid,text,text,text,text,text,text,text,text,text)', 'EXECUTE') then
        missing := missing || ' privilege:anon_save_report_atomic'; end if;
    if has_function_privilege('authenticated', 'public.save_report_atomic(uuid,text,text,text,text,text,text,text,text,text)', 'EXECUTE') then
        missing := missing || ' privilege:authenticated_save_report_atomic'; end if;
    if not has_function_privilege('service_role', 'public.save_report_atomic(uuid,text,text,text,text,text,text,text,text,text)', 'EXECUTE') then
        missing := missing || ' privilege:service_save_report_atomic_missing'; end if;

    if missing <> '' then
        raise exception 'INCOGNITO 0053 verification failed:%', missing;
    end if;
end
$$;

notify pgrst, 'reload schema';
-- END OF 0053
