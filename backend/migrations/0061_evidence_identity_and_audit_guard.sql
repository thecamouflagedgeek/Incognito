-- ==============================================================================
-- INCOGNITO 0061 (PROPOSAL — review before applying):
--   1. Explicit evidence_id on evidence_items (never derived from ciphertext paths).
--   2. Database-side atomic audit append guard + unique (report_id, seq).
-- ==============================================================================

alter table public.evidence_items add column if not exists evidence_id text;
create unique index if not exists evidence_items_report_evidence_uidx
    on public.evidence_items (report_id, evidence_id)
    where evidence_id is not null;

-- Backfill is intentionally not guessed from storage filenames. Rows created before this
-- migration must be mapped explicitly by an operator migration (see docs) or they are
-- reported and skipped by startup loading rather than reinterpreted as plaintext.

create unique index if not exists audit_events_report_seq_uidx
    on public.audit_events (report_id, ((metadata->>'seq')::integer))
    where event_type <> 'chain_anchor';

create or replace function public.append_audit_event_guarded(
    p_report_id uuid,
    p_event_type text,
    p_actor_role text,
    p_metadata jsonb,
    p_previous_hash text,
    p_event_hash text,
    p_expected_seq integer,
    p_expected_prev text,
    p_blockchain_tx_hash text default null
) returns boolean
language plpgsql
security definer
set search_path = public
as $$
declare
    current_seq integer;
    current_hash text;
begin
    -- Transaction-scoped advisory lock per report/case serializes concurrent workers.
    perform pg_advisory_xact_lock(hashtext(p_report_id::text));
    select coalesce(max((metadata->>'seq')::integer), 0)
      into current_seq
      from public.audit_events
     where report_id = p_report_id and event_type <> 'chain_anchor';
    select event_hash
      into current_hash
      from public.audit_events
     where report_id = p_report_id and event_type <> 'chain_anchor'
     order by (metadata->>'seq')::integer desc
     limit 1;
    if current_hash is null then
        current_hash := '0x' || repeat('00', 32);
    end if;
    if current_seq <> p_expected_seq - 1 or current_hash <> p_expected_prev then
        return false;
    end if;
    if (p_metadata->>'seq')::integer <> p_expected_seq then
        return false;
    end if;
    insert into public.audit_events
        (id, report_id, event_type, actor_role, metadata, previous_hash, event_hash, blockchain_tx_hash)
    values
        (gen_random_uuid(), p_report_id, p_event_type, p_actor_role, p_metadata,
         p_previous_hash, p_event_hash, p_blockchain_tx_hash);
    return true;
end;
$$;

revoke all on function public.append_audit_event_guarded(uuid, text, text, jsonb, text, text, integer, text, text)
    from anon, authenticated;
