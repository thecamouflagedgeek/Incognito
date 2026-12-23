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
    where event_type <> 'chain_anchor' and (metadata->>'seq') ~ '^[0-9]+$';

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
set search_path = pg_catalog
as $$
begin
    -- Compatibility entry point only: canonical append_audit_event owns the single
    -- database write implementation and applies the same per-report lock and chain checks.
    if p_event_type = 'chain_anchor' or p_metadata is null or not (p_metadata ? 'seq')
       or (p_metadata ->> 'seq') !~ '^[0-9]+$'
       or (p_metadata ->> 'seq')::integer <> p_expected_seq
       or p_previous_hash is distinct from p_expected_prev then
        return false;
    end if;
    perform public.append_audit_event(p_report_id, p_event_type, p_actor_role, p_metadata,
                                      p_previous_hash, p_event_hash, p_blockchain_tx_hash);
    return true;
exception
    when sqlstate 'P0001' then
        return false;
end;
$$;

revoke all on function public.append_audit_event_guarded(uuid, text, text, jsonb, text, text, integer, text, text)
    from public, anon, authenticated;
grant execute on function public.append_audit_event_guarded(uuid, text, text, jsonb, text, text, integer, text, text)
    to service_role;
