-- ==============================================================================
-- INCOGNITO 0054: private identity, invitation, and enrollment schema
--
-- Staff identities, invitations, and enrollment grants contain PII and
-- anonymous-enrollment metadata, so they live in the non-exposed
-- `incognito_private` schema. anon/authenticated (and even service_role) have no
-- direct schema or table access. The backend reaches them only through
-- SECURITY DEFINER functions in `public`, executable by service_role only, with
-- search_path=pg_catalog and schema-qualified table references.
--
-- Staff name/title/department are stored as AES-256-GCM ciphertext produced by
-- the backend (AAD binds the staff_id and field purpose) so a database dump does
-- not expose them. A ciphertext tuple copied from an invitation to an identity
-- uses the same staff_id-based AAD, so it stays decryptable after acceptance.
--
-- Additive only. Applied via the supported Supabase migration mechanism.
-- ==============================================================================

set local lock_timeout = '10s';
set local statement_timeout = '120s';

create schema if not exists incognito_private;
revoke all on schema incognito_private from public, anon, authenticated, service_role;

-- ------------------------------------------------------------------------------
-- Tables
-- ------------------------------------------------------------------------------
-- staff_identities:
--   auth_subject is the verified Supabase Auth JWT `sub` (a UUID). role is
--   authoritative; a token's role/user_metadata claim is never trusted.
--   disabled_at is checked on every protected request.
create table if not exists incognito_private.staff_identities (
    staff_id              text primary key check (char_length(btrim(staff_id)) between 1 and 64),
    auth_subject          text not null unique check (auth_subject ~
                              '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'),
    name_ciphertext       text not null check (char_length(name_ciphertext) >= 16),
    role                  text not null check (role in (
                              'hr_reviewer', 'assigned_investigator', 'committee_member',
                              'independent_reviewer', 'administrator')),
    title_ciphertext      text check (title_ciphertext is null or char_length(title_ciphertext) >= 16),
    department_ciphertext text check (department_ciphertext is null or char_length(department_ciphertext) >= 16),
    disabled_at           timestamptz,
    created_at            timestamptz not null default now(),
    updated_at            timestamptz not null default now()
);

-- staff_invitations:
--   Only the token hash is stored. invited_email (when present) is normalized
--   to lowercase trimmed form and is enforced against an Auth-confirmed email
--   supplied by the backend. revoked_at and used_at preserve history instead of
--   deleting rows. The partial unique index allows at most one open invitation
--   per staff identity; an expired open invitation is revoked by the creation
--   function before a new one is inserted.
create table if not exists incognito_private.staff_invitations (
    invitation_id         text primary key check (char_length(btrim(invitation_id)) between 1 and 64),
    token_hash            text not null unique check (token_hash ~ '^[0-9a-f]{64}$'),
    staff_id              text not null check (char_length(btrim(staff_id)) between 1 and 64),
    name_ciphertext       text not null check (char_length(name_ciphertext) >= 16),
    role                  text not null check (role in (
                              'hr_reviewer', 'assigned_investigator', 'committee_member',
                              'independent_reviewer', 'administrator')),
    title_ciphertext      text check (title_ciphertext is null or char_length(title_ciphertext) >= 16),
    department_ciphertext text check (department_ciphertext is null or char_length(department_ciphertext) >= 16),
    invited_email         text check (invited_email is null or (
                              invited_email = lower(btrim(invited_email))
                              and char_length(invited_email) between 3 and 320
                              and position('@' in invited_email) > 1)),
    bound_auth_subject    text check (bound_auth_subject is null or bound_auth_subject ~
                              '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'),
    created_by            text not null check (char_length(btrim(created_by)) between 1 and 64),
    created_at            timestamptz not null default now(),
    expires_at            timestamptz not null,
    revoked_at            timestamptz,
    used_at               timestamptz,
    used_by_auth_subject  text check (used_by_auth_subject is null or used_by_auth_subject ~
                              '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'),
    check (expires_at > created_at),
    check ((used_at is null) = (used_by_auth_subject is null)),
    check (bound_auth_subject is null
           or used_by_auth_subject is null
           or bound_auth_subject = used_by_auth_subject),
    check (revoked_at is null or used_at is null)
);

create unique index if not exists staff_invitations_open_staff_key
    on incognito_private.staff_invitations (staff_id)
    where used_at is null and revoked_at is null;

-- enrollment_grants:
--   employee_ref is nulled on consumption so the database does not retain an
--   employee-to-enrollment link after the grant is used. Exact DB clock is used
--   internally for expiry and single-use checks; the stored consumption time is
--   coarsened to the hour so it cannot be correlated with an on-chain timestamp.
create table if not exists incognito_private.enrollment_grants (
    grant_id            text primary key check (char_length(btrim(grant_id)) between 1 and 64),
    token_hash          text not null unique check (token_hash ~ '^[0-9a-f]{64}$'),
    employee_ref        text check (employee_ref is null
                                or (char_length(btrim(employee_ref)) between 1 and 64
                                    and employee_ref = btrim(employee_ref))),
    role                text not null default 'employee' check (role = 'employee'),
    created_at          timestamptz not null default now(),
    expires_at          timestamptz not null,
    used                boolean not null default false,
    consumed_at_bucket  timestamptz,
    check (expires_at > created_at),
    check (used = (consumed_at_bucket is not null)),
    check (used = (employee_ref is null))
);

alter table incognito_private.staff_identities enable row level security;
alter table incognito_private.staff_invitations enable row level security;
alter table incognito_private.enrollment_grants enable row level security;

-- No direct table grants to anyone except the owner: the backend uses the RPCs
-- below. PostgREST does not expose this schema.
revoke all on table incognito_private.staff_identities from public, anon, authenticated, service_role;
revoke all on table incognito_private.staff_invitations from public, anon, authenticated, service_role;
revoke all on table incognito_private.enrollment_grants from public, anon, authenticated, service_role;

-- ------------------------------------------------------------------------------
-- Service-role-only RPC functions (SECURITY DEFINER, pinned search_path)
-- ------------------------------------------------------------------------------

create or replace function public.resolve_staff_identity(p_sub text)
returns table (
    staff_id text, auth_subject text, name_ciphertext text, role text,
    title_ciphertext text, department_ciphertext text, disabled_at timestamptz
)
language sql
security definer
set search_path = pg_catalog
as $$
    select s.staff_id, s.auth_subject, s.name_ciphertext, s.role,
           s.title_ciphertext, s.department_ciphertext, s.disabled_at
      from incognito_private.staff_identities s
     where s.auth_subject = p_sub
$$;

create or replace function public.get_staff_identity(p_staff_id text)
returns table (
    staff_id text, auth_subject text, name_ciphertext text, role text,
    title_ciphertext text, department_ciphertext text, disabled_at timestamptz
)
language sql
security definer
set search_path = pg_catalog
as $$
    select s.staff_id, s.auth_subject, s.name_ciphertext, s.role,
           s.title_ciphertext, s.department_ciphertext, s.disabled_at
      from incognito_private.staff_identities s
     where s.staff_id = p_staff_id
$$;

create or replace function public.save_staff_identity(
    p_staff_id text,
    p_auth_subject text,
    p_name_ciphertext text,
    p_role text,
    p_title_ciphertext text,
    p_department_ciphertext text
) returns void
language plpgsql
security definer
set search_path = pg_catalog
as $$
begin
    insert into incognito_private.staff_identities
        (staff_id, auth_subject, name_ciphertext, role, title_ciphertext, department_ciphertext)
    values
        (btrim(p_staff_id), p_auth_subject, p_name_ciphertext, p_role,
         nullif(btrim(coalesce(p_title_ciphertext, '')), ''),
         nullif(btrim(coalesce(p_department_ciphertext, '')), ''))
    on conflict (staff_id) do update set
        auth_subject = excluded.auth_subject,
        name_ciphertext = excluded.name_ciphertext,
        role = excluded.role,
        title_ciphertext = excluded.title_ciphertext,
        department_ciphertext = excluded.department_ciphertext,
        updated_at = now();
end
$$;

create or replace function public.set_staff_disabled(p_staff_id text, p_disabled boolean)
returns boolean
language plpgsql
security definer
set search_path = pg_catalog
as $$
begin
    update incognito_private.staff_identities
       set disabled_at = case when p_disabled then now() else null end,
           updated_at = now()
     where staff_id = p_staff_id;
    return found;
end
$$;

create or replace function public.create_staff_invitation(
    p_invitation_id text,
    p_token_hash text,
    p_staff_id text,
    p_name_ciphertext text,
    p_role text,
    p_title_ciphertext text,
    p_department_ciphertext text,
    p_invited_email text,
    p_bound_auth_subject text,
    p_created_by text,
    p_ttl_seconds double precision
) returns jsonb
language plpgsql
security definer
set search_path = pg_catalog
as $$
declare
    v_email text;
    v_bound text;
    v_created_by text;
    v_row incognito_private.staff_invitations%rowtype;
begin
    if p_ttl_seconds is null or p_ttl_seconds <= 0 then
        raise exception 'invite_invalid_ttl' using errcode = 'P0001';
    end if;
    if p_token_hash is null or p_token_hash !~ '^[0-9a-f]{64}$' then
        raise exception 'invite_invalid' using errcode = 'P0001';
    end if;
    if p_name_ciphertext is null or char_length(btrim(p_name_ciphertext)) < 16 then
        raise exception 'invite_invalid' using errcode = 'P0001';
    end if;
    v_email := nullif(lower(btrim(coalesce(p_invited_email, ''))), '');
    if v_email is not null and (char_length(v_email) < 3 or position('@' in v_email) < 2) then
        raise exception 'invite_invalid_email' using errcode = 'P0001';
    end if;
    v_bound := nullif(btrim(coalesce(p_bound_auth_subject, '')), '');
    v_created_by := nullif(btrim(coalesce(p_created_by, '')), '');
    if v_created_by is null then
        raise exception 'invite_invalid_creator' using errcode = 'P0001';
    end if;

    -- An expired open invitation no longer blocks a fresh one. It is revoked,
    -- not deleted, preserving history.
    update incognito_private.staff_invitations
       set revoked_at = now()
     where staff_id = btrim(p_staff_id)
       and used_at is null
       and revoked_at is null
       and expires_at <= now();

    insert into incognito_private.staff_invitations
        (invitation_id, token_hash, staff_id, name_ciphertext, role,
         title_ciphertext, department_ciphertext, invited_email,
         bound_auth_subject, created_by, expires_at)
    values
        (btrim(p_invitation_id), p_token_hash, btrim(p_staff_id), p_name_ciphertext, p_role,
         nullif(btrim(coalesce(p_title_ciphertext, '')), ''),
         nullif(btrim(coalesce(p_department_ciphertext, '')), ''),
         v_email, v_bound, v_created_by,
         now() + make_interval(secs => p_ttl_seconds))
    returning * into v_row;

    return jsonb_build_object(
        'invitation_id', v_row.invitation_id,
        'staff_id', v_row.staff_id,
        'role', v_row.role,
        'invited_email', v_row.invited_email,
        'bound_auth_subject', v_row.bound_auth_subject,
        'created_at', v_row.created_at,
        'expires_at', v_row.expires_at
    );
exception
    when unique_violation then
        raise exception 'invite_exists' using errcode = 'P0001';
end
$$;

create or replace function public.revoke_staff_invitation(p_invitation_id text)
returns boolean
language plpgsql
security definer
set search_path = pg_catalog
as $$
begin
    update incognito_private.staff_invitations
       set revoked_at = now()
     where invitation_id = p_invitation_id
       and used_at is null
       and revoked_at is null;
    return found;
end
$$;

create or replace function public.accept_staff_invitation(
    p_token_hash text,
    p_sub text,
    p_email text
) returns jsonb
language plpgsql
security definer
set search_path = pg_catalog
as $$
declare
    v_uuid constant text := '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$';
    v_inv incognito_private.staff_invitations%rowtype;
    v_email text;
    v_staff incognito_private.staff_identities%rowtype;
begin
    if p_token_hash is null or p_token_hash !~ '^[0-9a-f]{64}$' then
        raise exception 'invite_invalid' using errcode = 'P0001';
    end if;
    if p_sub is null or p_sub !~ v_uuid then
        raise exception 'invite_subject_invalid' using errcode = 'P0001';
    end if;

    -- FOR UPDATE serialises concurrent acceptance attempts; the loser then sees
    -- used_at and fails without creating a second identity.
    select * into v_inv
      from incognito_private.staff_invitations
     where token_hash = p_token_hash
     for update;

    if not found then
        raise exception 'invite_invalid' using errcode = 'P0001';
    end if;
    if v_inv.revoked_at is not null then
        raise exception 'invite_revoked' using errcode = 'P0001';
    end if;
    if v_inv.used_at is not null then
        raise exception 'invite_used' using errcode = 'P0001';
    end if;
    if v_inv.expires_at <= now() then
        raise exception 'invite_expired' using errcode = 'P0001';
    end if;
    if v_inv.bound_auth_subject is not null and v_inv.bound_auth_subject <> p_sub then
        raise exception 'invite_subject_mismatch' using errcode = 'P0001';
    end if;
    if v_inv.invited_email is not null then
        v_email := nullif(lower(btrim(coalesce(p_email, ''))), '');
        if v_email is null or v_email <> v_inv.invited_email then
            raise exception 'invite_email_mismatch' using errcode = 'P0001';
        end if;
    end if;
    if exists (select 1 from incognito_private.staff_identities where auth_subject = p_sub) then
        raise exception 'staff_exists' using errcode = 'P0001';
    end if;
    if exists (select 1 from incognito_private.staff_identities where staff_id = v_inv.staff_id) then
        raise exception 'staff_exists' using errcode = 'P0001';
    end if;

    update incognito_private.staff_invitations
       set used_at = now(), used_by_auth_subject = p_sub
     where invitation_id = v_inv.invitation_id;

    -- Plain INSERT, never an upsert: acceptance must not overwrite an existing
    -- identity. Any unique violation rolls the whole function back.
    insert into incognito_private.staff_identities
        (staff_id, auth_subject, name_ciphertext, role, title_ciphertext, department_ciphertext)
    values
        (v_inv.staff_id, p_sub, v_inv.name_ciphertext, v_inv.role,
         v_inv.title_ciphertext, v_inv.department_ciphertext)
    returning * into v_staff;

    return jsonb_build_object(
        'staff_id', v_staff.staff_id,
        'auth_subject', v_staff.auth_subject,
        'name_ciphertext', v_staff.name_ciphertext,
        'role', v_staff.role,
        'title_ciphertext', v_staff.title_ciphertext,
        'department_ciphertext', v_staff.department_ciphertext,
        'disabled_at', v_staff.disabled_at
    );
exception
    when unique_violation then
        raise exception 'staff_exists' using errcode = 'P0001';
end
$$;

create or replace function public.create_enrollment_grant(
    p_grant_id text,
    p_token_hash text,
    p_employee_ref text,
    p_ttl_seconds double precision
) returns jsonb
language plpgsql
security definer
set search_path = pg_catalog
as $$
declare
    v_ref text := btrim(coalesce(p_employee_ref, ''));
    v_row incognito_private.enrollment_grants%rowtype;
begin
    if p_ttl_seconds is null or p_ttl_seconds <= 0 then
        raise exception 'enroll_invalid_ttl' using errcode = 'P0001';
    end if;
    if p_token_hash is null or p_token_hash !~ '^[0-9a-f]{64}$' then
        raise exception 'enroll_invalid' using errcode = 'P0001';
    end if;
    if v_ref = '' then
        raise exception 'enroll_invalid' using errcode = 'P0001';
    end if;

    insert into incognito_private.enrollment_grants
        (grant_id, token_hash, employee_ref, expires_at)
    values
        (btrim(p_grant_id), p_token_hash, v_ref,
         now() + make_interval(secs => p_ttl_seconds))
    returning * into v_row;

    return jsonb_build_object(
        'grant_id', v_row.grant_id,
        'employee_ref', v_row.employee_ref,
        'role', v_row.role,
        'created_at', v_row.created_at,
        'expires_at', v_row.expires_at
    );
exception
    when unique_violation then
        raise exception 'grant_exists' using errcode = 'P0001';
end
$$;

create or replace function public.consume_enrollment_grant(p_token_hash text)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog
as $$
declare
    v_row incognito_private.enrollment_grants%rowtype;
    v_bucket timestamptz;
begin
    if p_token_hash is null or p_token_hash !~ '^[0-9a-f]{64}$' then
        raise exception 'enroll_invalid' using errcode = 'P0001';
    end if;

    select * into v_row
      from incognito_private.enrollment_grants
     where token_hash = p_token_hash
     for update;

    if not found then
        raise exception 'enroll_invalid' using errcode = 'P0001';
    end if;
    if v_row.used then
        raise exception 'enroll_used' using errcode = 'P0001';
    end if;
    if v_row.expires_at <= now() then
        raise exception 'enroll_expired' using errcode = 'P0001';
    end if;

    -- Exact clock is used for the checks above. The recorded time is coarsened
    -- to the hour and employee_ref is removed so the grant cannot be linked to
    -- the employee or timed against an on-chain enrollment.
    v_bucket := date_trunc('hour', now());
    update incognito_private.enrollment_grants
       set used = true,
           consumed_at_bucket = v_bucket,
           employee_ref = null
     where grant_id = v_row.grant_id;

    return jsonb_build_object(
        'grant_id', v_row.grant_id,
        'role', v_row.role,
        'consumed_at_bucket', v_bucket
    );
end
$$;

-- ------------------------------------------------------------------------------
-- Function privileges: service_role only.
-- ------------------------------------------------------------------------------
revoke all on function public.resolve_staff_identity(text) from public, anon, authenticated;
revoke all on function public.get_staff_identity(text) from public, anon, authenticated;
revoke all on function public.save_staff_identity(text, text, text, text, text, text)
    from public, anon, authenticated;
revoke all on function public.set_staff_disabled(text, boolean) from public, anon, authenticated;
revoke all on function public.create_staff_invitation(
    text, text, text, text, text, text, text, text, text, text, double precision)
    from public, anon, authenticated;
revoke all on function public.revoke_staff_invitation(text) from public, anon, authenticated;
revoke all on function public.accept_staff_invitation(text, text, text) from public, anon, authenticated;
revoke all on function public.create_enrollment_grant(text, text, text, double precision)
    from public, anon, authenticated;
revoke all on function public.consume_enrollment_grant(text) from public, anon, authenticated;

grant execute on function public.resolve_staff_identity(text) to service_role;
grant execute on function public.get_staff_identity(text) to service_role;
grant execute on function public.save_staff_identity(text, text, text, text, text, text) to service_role;
grant execute on function public.set_staff_disabled(text, boolean) to service_role;
grant execute on function public.create_staff_invitation(
    text, text, text, text, text, text, text, text, text, text, double precision) to service_role;
grant execute on function public.revoke_staff_invitation(text) to service_role;
grant execute on function public.accept_staff_invitation(text, text, text) to service_role;
grant execute on function public.create_enrollment_grant(text, text, text, double precision) to service_role;
grant execute on function public.consume_enrollment_grant(text) to service_role;

-- ------------------------------------------------------------------------------
-- Post-migration metadata assertions
-- ------------------------------------------------------------------------------
do $$
declare
    missing text := '';
begin
    if to_regclass('incognito_private.staff_identities') is null then missing := missing || ' table:staff_identities'; end if;
    if to_regclass('incognito_private.staff_invitations') is null then missing := missing || ' table:staff_invitations'; end if;
    if to_regclass('incognito_private.enrollment_grants') is null then missing := missing || ' table:enrollment_grants'; end if;

    if not exists (select 1 from information_schema.columns
                   where table_schema = 'incognito_private' and table_name = 'staff_identities'
                     and column_name = 'name_ciphertext') then
        missing := missing || ' column:staff_identities.name_ciphertext'; end if;
    if not exists (select 1 from information_schema.columns
                   where table_schema = 'incognito_private' and table_name = 'staff_invitations'
                     and column_name = 'bound_auth_subject') then
        missing := missing || ' column:staff_invitations.bound_auth_subject'; end if;

    if not exists (select 1 from pg_indexes where schemaname = 'incognito_private'
                     and indexname = 'staff_invitations_open_staff_key') then
        missing := missing || ' index:staff_invitations_open_staff_key'; end if;

    if not (select relrowsecurity from pg_class where oid = 'incognito_private.staff_identities'::regclass) then
        missing := missing || ' rls:staff_identities'; end if;
    if not (select relrowsecurity from pg_class where oid = 'incognito_private.staff_invitations'::regclass) then
        missing := missing || ' rls:staff_invitations'; end if;
    if not (select relrowsecurity from pg_class where oid = 'incognito_private.enrollment_grants'::regclass) then
        missing := missing || ' rls:enrollment_grants'; end if;

    if has_schema_privilege('anon', 'incognito_private', 'USAGE') then
        missing := missing || ' privilege:anon_private_schema'; end if;
    if has_schema_privilege('authenticated', 'incognito_private', 'USAGE') then
        missing := missing || ' privilege:authenticated_private_schema'; end if;
    if has_schema_privilege('service_role', 'incognito_private', 'USAGE') then
        missing := missing || ' privilege:service_private_schema'; end if;

    if has_table_privilege('anon', 'incognito_private.staff_identities', 'SELECT') then
        missing := missing || ' privilege:anon_staff_select'; end if;
    if has_table_privilege('authenticated', 'incognito_private.staff_identities', 'SELECT') then
        missing := missing || ' privilege:authenticated_staff_select'; end if;
    if has_table_privilege('service_role', 'incognito_private.staff_identities', 'SELECT') then
        missing := missing || ' privilege:service_staff_direct_select'; end if;
    if has_table_privilege('service_role', 'incognito_private.staff_invitations', 'SELECT') then
        missing := missing || ' privilege:service_invitations_direct_select'; end if;
    if has_table_privilege('service_role', 'incognito_private.enrollment_grants', 'SELECT') then
        missing := missing || ' privilege:service_grants_direct_select'; end if;

    if has_function_privilege('anon', 'public.accept_staff_invitation(text,text,text)', 'EXECUTE') then
        missing := missing || ' privilege:anon_accept_invitation'; end if;
    if has_function_privilege('authenticated', 'public.accept_staff_invitation(text,text,text)', 'EXECUTE') then
        missing := missing || ' privilege:authenticated_accept_invitation'; end if;
    if not has_function_privilege('service_role', 'public.accept_staff_invitation(text,text,text)', 'EXECUTE') then
        missing := missing || ' privilege:service_accept_invitation_missing'; end if;
    if has_function_privilege('anon', 'public.resolve_staff_identity(text)', 'EXECUTE') then
        missing := missing || ' privilege:anon_resolve_staff'; end if;
    if has_function_privilege('anon', 'public.consume_enrollment_grant(text)', 'EXECUTE') then
        missing := missing || ' privilege:anon_consume_enrollment'; end if;
    if has_function_privilege('authenticated', 'public.create_staff_invitation(text,text,text,text,text,text,text,text,text,text,double precision)', 'EXECUTE') then
        missing := missing || ' privilege:authenticated_create_invitation'; end if;
    if not has_function_privilege('service_role', 'public.consume_enrollment_grant(text)', 'EXECUTE') then
        missing := missing || ' privilege:service_consume_enrollment_missing'; end if;
    if not has_function_privilege('service_role', 'public.save_staff_identity(text,text,text,text,text,text)', 'EXECUTE') then
        missing := missing || ' privilege:service_save_staff_missing'; end if;

    -- Every RPC here must be SECURITY DEFINER with a pinned search_path.
    if exists (
        select 1 from pg_proc p join pg_namespace n on n.oid = p.pronamespace
         where n.nspname = 'public'
           and p.proname in ('resolve_staff_identity', 'get_staff_identity', 'save_staff_identity',
                             'set_staff_disabled', 'create_staff_invitation', 'revoke_staff_invitation',
                             'accept_staff_invitation', 'create_enrollment_grant', 'consume_enrollment_grant')
           and (not p.prosecdef or not (coalesce(p.proconfig, '{}') @> array['search_path=pg_catalog']))
    ) then
        missing := missing || ' function:security_definer_or_search_path'; end if;

    if missing <> '' then
        raise exception 'INCOGNITO 0054 verification failed:%', missing;
    end if;
end
$$;

notify pgrst, 'reload schema';
-- END OF 0054
