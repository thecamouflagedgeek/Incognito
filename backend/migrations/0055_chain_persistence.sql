-- ==============================================================================
-- INCOGNITO 0055: chain-owned membership/nullifier storage (subset of 0040)
--
-- 0040_chain.sql was written against a different audit schema (audit_events with
-- case_id/seq and a separate audit_anchors table). The live canonical project
-- uses public.audit_events (see 0053), so 0040's audit sections must NOT be
-- applied there. This migration carries only the two tables that
-- app/chain/zk_repo.py (PostgresZkRepository) actually uses, keeping the same
-- columns. zk_nullifiers.nullifier is the PRIMARY KEY, which gives the global
-- nullifier uniqueness the current ZkRepository interface relies on without
-- duplicating any proof logic. No blockchain code or contract is changed.
-- ==============================================================================

set local lock_timeout = '10s';
set local statement_timeout = '120s';

create table if not exists public.zk_members (
    member_index        integer primary key,
    identity_commitment numeric(78,0) not null unique,
    merkle_root         numeric(78,0) not null,
    tx_hash             text not null,
    created_at          timestamptz not null default now()
);

create table if not exists public.zk_nullifiers (
    nullifier  numeric(78,0) primary key,
    scope      numeric(78,0) not null,
    message    numeric(78,0) not null,
    kind       text not null,
    tx_hash    text not null,
    created_at timestamptz not null default now()
);

-- Not exposed to PostgREST clients; the chain repository connects directly via
-- DATABASE_URL as the database owner. No client or service_role grants.
alter table public.zk_members enable row level security;
alter table public.zk_nullifiers enable row level security;
revoke all on table public.zk_members, public.zk_nullifiers
    from public, anon, authenticated, service_role;

do $$
declare
    missing text := '';
begin
    if to_regclass('public.zk_members') is null then missing := missing || ' table:zk_members'; end if;
    if to_regclass('public.zk_nullifiers') is null then missing := missing || ' table:zk_nullifiers'; end if;
    if not exists (select 1 from pg_indexes where schemaname = 'public'
                     and indexname = 'zk_nullifiers_pkey') then
        missing := missing || ' index:zk_nullifiers_pkey'; end if;
    if not (select relrowsecurity from pg_class where oid = 'public.zk_members'::regclass) then
        missing := missing || ' rls:zk_members'; end if;
    if not (select relrowsecurity from pg_class where oid = 'public.zk_nullifiers'::regclass) then
        missing := missing || ' rls:zk_nullifiers'; end if;
    if has_table_privilege('anon', 'public.zk_members', 'SELECT') then
        missing := missing || ' privilege:anon_zk_members'; end if;
    if has_table_privilege('authenticated', 'public.zk_nullifiers', 'SELECT') then
        missing := missing || ' privilege:authenticated_zk_nullifiers'; end if;
    if missing <> '' then
        raise exception 'INCOGNITO 0055 verification failed:%', missing;
    end if;
end
$$;

notify pgrst, 'reload schema';
-- END OF 0055
