-- INCOGNITO 0056: repair and assert the canonical append-only audit RPC.
-- Applied 0053 is immutable; this replacement corrects live drift without rewriting audit rows.
-- Every application audit write, including anchors, goes through this one RPC.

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

    -- Transaction lock is database-wide per report, not process-local.
    perform pg_advisory_xact_lock(hashtextextended(p_report_id::text, 0));

    -- Exact retry is idempotent and cannot add a second copy.
    select e.id into v_id
      from public.audit_events as e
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
          from public.audit_events as e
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
        -- Concurrent exact retries may hit the unique event-hash index; return the persisted id.
        select e.id into v_id
          from public.audit_events as e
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

-- Keep the optional 0061-compatible entry point as a hardened adapter only: its insert delegates
-- to the canonical function above, so there is still one database write implementation.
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
    if p_event_type = 'chain_anchor' or p_metadata is null
       or not (p_metadata ? 'seq')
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
end
$$;
revoke all on function public.append_audit_event_guarded(uuid, text, text, jsonb, text, text, integer, text, text)
    from public, anon, authenticated;
grant execute on function public.append_audit_event_guarded(uuid, text, text, jsonb, text, text, integer, text, text)
    to service_role;

do $$
declare
    v_oid oid := 'public.append_audit_event(uuid,text,text,jsonb,text,text,text)'::regprocedure;
    v_guard_oid oid := 'public.append_audit_event_guarded(uuid,text,text,jsonb,text,text,integer,text,text)'::regprocedure;
    v_definition text;
begin
    select pg_get_functiondef(v_oid) into v_definition;
    if v_definition not like '%hashtextextended(%' or v_definition like '%hashtexttextended(%' then
        raise exception 'INCOGNITO 0056 audit RPC lock function assertion failed';
    end if;
    if not (select prosecdef and proconfig @> array['search_path=pg_catalog']
              from pg_proc where oid = v_oid)
       or not (select prosecdef and proconfig @> array['search_path=pg_catalog']
                 from pg_proc where oid = v_guard_oid) then
        raise exception 'INCOGNITO 0056 audit RPC security-definer/search_path assertion failed';
    end if;
    if exists (select 1 from aclexplode((select proacl from pg_proc where oid = v_oid)) as acl
               where acl.grantee = 0 and acl.privilege_type = 'EXECUTE')
       or has_function_privilege('anon', v_oid, 'EXECUTE')
       or has_function_privilege('authenticated', v_oid, 'EXECUTE')
       or not has_function_privilege('service_role', v_oid, 'EXECUTE') then
        raise exception 'INCOGNITO 0056 canonical audit RPC grants assertion failed';
    end if;
    if exists (select 1 from aclexplode((select proacl from pg_proc where oid = v_guard_oid)) as acl
               where acl.grantee = 0 and acl.privilege_type = 'EXECUTE')
       or has_function_privilege('anon', v_guard_oid, 'EXECUTE')
       or has_function_privilege('authenticated', v_guard_oid, 'EXECUTE')
       or not has_function_privilege('service_role', v_guard_oid, 'EXECUTE') then
        raise exception 'INCOGNITO 0056 guarded audit adapter grants assertion failed';
    end if;
end
$$;

notify pgrst, 'reload schema';
