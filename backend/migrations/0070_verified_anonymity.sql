-- Apply after 0040. Use a dedicated database/schema per Semaphore deployment.
create table if not exists zk_invites (
    digest bytea primary key check (octet_length(digest) = 32),
    group_id numeric(78,0) not null,
    expires_at timestamptz not null
);
alter table zk_nullifiers add column if not exists group_id numeric(78,0);
alter table zk_nullifiers add column if not exists case_ref text;
alter table zk_nullifiers add column if not exists payload_digest bytea;
-- Only the trusted backend database role may access these tables.
revoke all on zk_invites, zk_nullifiers, zk_members from public;
do $$
declare client_role text;
begin
    for client_role in select rolname from pg_roles where rolname in ('anon', 'authenticated') loop
        execute format('revoke all on zk_invites, zk_nullifiers, zk_members from %I', client_role);
    end loop;
end $$;
alter table zk_invites enable row level security;
alter table zk_nullifiers enable row level security;
alter table zk_members enable row level security;
-- 0053 revoked default table grants; only the trusted backend role may redeem these.
grant select, insert, delete on public.zk_invites to service_role;
