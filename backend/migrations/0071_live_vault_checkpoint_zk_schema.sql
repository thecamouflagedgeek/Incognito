-- INCOGNITO 0071: reconcile additive vault/checkpoint/zk schema against live 0055.
-- This is intentionally idempotent and keeps the existing 0055 zk table contracts intact.

-- 0061-compatible evidence identity column; existing unidentified rows are not guessed/backfilled.
alter table public.evidence_items add column if not exists evidence_id text;
create unique index if not exists evidence_items_report_evidence_uidx
    on public.evidence_items (report_id, evidence_id)
    where evidence_id is not null;

-- Sequence uniqueness is already protected by 0053; this typed index gives 0061 consumers the
-- expected index name and ignores malformed legacy metadata rather than failing on its cast.
create unique index if not exists audit_events_report_seq_uidx
    on public.audit_events (report_id, ((metadata ->> 'seq')::integer))
    where event_type <> 'chain_anchor' and (metadata ->> 'seq') ~ '^[0-9]+$';

-- 0060 signed external checkpoints. The signing private key stays outside the database.
create table if not exists public.audit_checkpoints (
    id uuid primary key,
    case_id text not null,
    seq integer not null check (seq >= 1),
    head text not null check (head ~ '^0x[0-9a-f]{64}$'),
    key_id text not null,
    algorithm text not null default 'Ed25519',
    version integer not null default 1,
    created_at timestamptz not null,
    checkpoint_sha256 text not null check (checkpoint_sha256 ~ '^[0-9a-f]{64}$'),
    signature text not null
);
create index if not exists audit_checkpoints_case_idx on public.audit_checkpoints (case_id, seq);
alter table public.audit_checkpoints enable row level security;
revoke all on table public.audit_checkpoints from public, anon, authenticated;
revoke update, delete, truncate on table public.audit_checkpoints from service_role;
grant select, insert on table public.audit_checkpoints to service_role;

-- 0070 additions compatible with the 0055 definitions:
-- zk_members remains keyed by member_index/identity_commitment/merkle_root/tx_hash;
-- zk_nullifiers keeps nullifier/scope/message/kind/tx_hash and gains nullable proof context.
create table if not exists public.zk_invites (
    digest bytea primary key check (octet_length(digest) = 32),
    group_id numeric(78,0) not null,
    expires_at timestamptz not null
);
alter table public.zk_nullifiers add column if not exists group_id numeric(78,0);
alter table public.zk_nullifiers add column if not exists case_ref text;
alter table public.zk_nullifiers add column if not exists payload_digest bytea;

alter table public.zk_invites enable row level security;
alter table public.zk_nullifiers enable row level security;
alter table public.zk_members enable row level security;
revoke all on table public.zk_invites, public.zk_nullifiers, public.zk_members from public, anon, authenticated;
grant select, insert, delete on table public.zk_invites to service_role;

-- Reassert the guard RPC's least-privilege boundary for installations that had applied 0061
-- separately. The application uses append_audit_event as the only write API; this is a protected
-- compatibility adapter and delegates to that canonical implementation (0056).
alter function public.append_audit_event_guarded(uuid, text, text, jsonb, text, text, integer, text, text)
    set search_path = pg_catalog;
revoke all on function public.append_audit_event_guarded(uuid, text, text, jsonb, text, text, integer, text, text)
    from public, anon, authenticated;
grant execute on function public.append_audit_event_guarded(uuid, text, text, jsonb, text, text, integer, text, text)
    to service_role;

do $$
declare
    guarded oid := 'public.append_audit_event_guarded(uuid,text,text,jsonb,text,text,integer,text,text)'::regprocedure;
begin
    if not exists (select 1 from pg_attribute where attrelid = 'public.evidence_items'::regclass
                   and attname = 'evidence_id' and not attisdropped) then
        raise exception 'INCOGNITO 0071 evidence_items.evidence_id missing';
    end if;
    if not exists (select 1 from pg_class where oid = 'public.audit_checkpoints'::regclass and relrowsecurity)
       or not exists (select 1 from pg_class where oid = 'public.zk_invites'::regclass and relrowsecurity) then
        raise exception 'INCOGNITO 0071 RLS verification failed';
    end if;
    if not has_table_privilege('service_role', 'public.audit_checkpoints', 'SELECT')
       or not has_table_privilege('service_role', 'public.audit_checkpoints', 'INSERT')
       or has_table_privilege('service_role', 'public.audit_checkpoints', 'UPDATE')
       or has_table_privilege('service_role', 'public.audit_checkpoints', 'DELETE') then
        raise exception 'INCOGNITO 0071 audit_checkpoints privilege verification failed';
    end if;
    if not has_table_privilege('service_role', 'public.zk_invites', 'DELETE')
       or not has_table_privilege('service_role', 'public.zk_nullifiers', 'UPDATE')
       or not has_table_privilege('service_role', 'public.zk_members', 'INSERT') then
        raise exception 'INCOGNITO 0071 zk service_role privilege verification failed';
    end if;
    if not (select prosecdef and proconfig @> array['search_path=pg_catalog'] from pg_proc where oid = guarded)
       or has_function_privilege('anon', guarded, 'EXECUTE')
       or has_function_privilege('authenticated', guarded, 'EXECUTE')
       or not has_function_privilege('service_role', guarded, 'EXECUTE')
       or exists (select 1 from aclexplode((select proacl from pg_proc where oid = guarded)) a
                  where a.grantee = 0 and a.privilege_type = 'EXECUTE') then
        raise exception 'INCOGNITO 0071 guarded audit RPC privilege verification failed';
    end if;
end
$$;

notify pgrst, 'reload schema';
