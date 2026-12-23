-- ==============================================================================
-- INCOGNITO 0060 (PROPOSAL — review before applying): signed audit checkpoints
-- Append-only rows signing the audit-chain head of a case with an Ed25519 key kept
-- outside the database and repository. Verifiers trust published public keys, so
-- database-level rewriting of audit events still cannot forge a checkpoint.
-- ==============================================================================
create table if not exists public.audit_checkpoints (
    id                uuid primary key,
    case_id           text not null,
    seq               integer not null check (seq >= 1),
    head              text not null check (head ~ '^0x[0-9a-f]{64}$'),
    key_id            text not null,
    algorithm         text not null default 'Ed25519',
    version           integer not null default 1,
    created_at        timestamptz not null,
    checkpoint_sha256 text not null check (checkpoint_sha256 ~ '^[0-9a-f]{64}$'),
    signature         text not null
);
create index if not exists audit_checkpoints_case_idx on public.audit_checkpoints (case_id, seq);
alter table public.audit_checkpoints enable row level security;
revoke all on table public.audit_checkpoints from public, anon, authenticated;
revoke update, delete, truncate on table public.audit_checkpoints from service_role;
grant select, insert on table public.audit_checkpoints to service_role;
