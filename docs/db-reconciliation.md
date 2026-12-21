# Supabase Schema Reconciliation Audit

- **Date:** 2026-12-21
- **Scope:** Read-only reconciliation of the live Supabase schema against `backend/migrations/0050_supabase_persistence.sql`, `backend/app/core/supabase_repo.py`, `backend/app/core/supabase_audit.py`, and the persistence needs of `backend/app/repositories/identity.py`.
- **Project:** single Supabase project `mmshnhvvxujzbkehooqo` (project-scoped MCP; no account-level project tools exposed).
- **Branch:** `feat/backend-auth-consolidation`
- **Result:** No missing columns in the seven existing canonical tables. The blocking mismatch is that `public.report_workflow` (proposed in 0051) does not exist live. Six FK-covering indexes are missing, `audit_events` is mutable by `service_role` despite the append-only intent, and staff/identity persistence tables do not exist. A proposed additive migration is at `backend/migrations/0052_supabase_reconciliation_proposal.sql`; it was **not applied**.

## 1. Read-only safety gate

### 1.1 MCP connection and project scope

- `opencode-cli mcp list` reported `supabase connected` (and an unrelated `aws-mcp` failure: no AWS credentials).
- The existing Supabase MCP URL contains `project_ref=mmshnhvvxujzbkehooqo` and `read_only=true`. MCP configuration was **not modified**.
- `get_project_url()` returned `https://mmshnhvvxujzbkehooqo.supabase.co` (one project).
- `list_branches()` returned an empty list `[]`.
- No account-level tools such as `list_projects`, `create_project`, `apply_migration`, `deploy_edge_function`, `create_branch`, or storage mutation tools are exposed.

### 1.2 Server-side read-only enforcement

The session query returned:

| Setting | Observed value |
|---|---|
| `current_user` | `supabase_read_only_user` |
| `current_database` | `postgres` |
| `transaction_read_only` | `on` |
| `default_transaction_read_only` | `on` |
| `server_version` | `17.11` |

No write was attempted to test enforcement. The read-only role and read-only transaction settings are server-side enforcement; all SQL executed in this audit was `SELECT` against `information_schema`, `pg_catalog`, or storage metadata. No report, message, evidence, or audit content rows were queried.

### 1.3 Tool classification (all 17 exposed tools)

| Tool | Classification | Used | Notes |
|---|---|---|---|
| `execute_sql` | Raw SQL surface; server-enforced read-only in this session | Yes | Only `SELECT` metadata queries. Never invoked for DDL/DML. |
| `generate_typescript_types` | Read-only metadata | No | Not needed for the audit. |
| `get_advisors` | Read-only advisor metadata | Yes | Security, performance, health. |
| `get_edge_function` | Read-only source retrieval | No | Avoided reading function source/secrets. |
| `get_issues` | Read-only issue metadata | Yes | `type="all"`, `severity="info"`. |
| `get_notebook` | Read-only notebook retrieval | No | Not needed. |
| `get_project_url` | Read-only metadata | Yes | Confirmed single project URL. |
| `get_publishable_keys` | Read-only key retrieval | No | Avoided printing keys. |
| `list_branches` | Read-only metadata | Yes | Returned `[]`. |
| `list_edge_functions` | Read-only metadata | No | Not needed. |
| `list_extensions` | Read-only metadata | Yes | Used to inventory extensions. |
| `list_migrations` | Read-only metadata | Yes | Returned `[]` (no tracked CLI migrations). |
| `list_notebooks` | Read-only metadata | No | Not needed. |
| `list_tables` | Read-only metadata | Yes | `schemas=["public"]`, `verbose=true`. |
| `query_logs` | Read-only ClickHouse SQL | No | Not needed; no log content inspected. |
| `run_notebook` | Potentially mutating (runs stored SQL cells) | No | Not needed; avoided. |
| `search_docs` | Read-only documentation search | Yes | Confirmed Supabase read-only mode semantics. |

`apply_migration` was **not exposed** in the 17 tools. The only raw-SQL tool was `execute_sql`, and the live session proved read-only enforcement (`supabase_read_only_user`, `transaction_read_only=on`). The hard-stop condition was therefore not triggered.

## 2. Repository state

- `git branch --show-current`: `feat/backend-auth-consolidation`
- `git status --short --branch`: clean at the start of Task 1 (`## feat/backend-auth-consolidation...origin/feat/backend-auth-consolidation`).
- No changes were made to `blockchain/`, `mobile/`, existing migrations, `SupabaseRepository`, or open PRs. Flutter was not run.

## 3. Live schema inventory (observed facts)

### 3.1 Tables present in `public`

`list_tables({schemas:["public"], verbose:true})` reported seven tables, all with `rls_enabled: true` and `rows: 0`:

1. `public.reports`
2. `public.evidence_items`
3. `public.committee_challenges`
4. `public.witness_invitations`
5. `public.investigation_messages`
6. `public.audit_events`
7. `public.incident_correlations`

`list_migrations()` returned `[]`. A direct `to_regclass` check confirmed these are absent:

- `public.report_workflow` (proposed in 0051)
- `public.staff_identities`, `public.staff_invitations`, `public.enrollment_grants` (proposed identity tables)
- `public.zk_members`, `public.zk_nullifiers`, `public.audit_anchors` (tables from `0040_chain.sql`, outside this reconciliation scope)

Note: `pg_class.reltuples` was `-1` for all seven tables (never analyzed); the `rows: 0` values above are what the MCP `list_tables` metadata reported. No content rows were read.

### 3.2 Columns, types, nullability, defaults, checks

#### `public.reports`

| Column | Type | Null | Default / checks |
|---|---|---|---|
| `id` | `uuid` | NO | `gen_random_uuid()`; PK |
| `public_reference` | `text` | NO | UNIQUE |
| `category` | `text` | NO | — |
| `summary_ciphertext` | `text` | YES | — |
| `description_ciphertext` | `text` | NO | — |
| `severity` | `text` | NO | default `'medium'`; CHECK `low`, `medium`, `high`, `critical` |
| `status` | `text` | NO | default `'submitted'`; CHECK `submitted`, `triage`, `under_review`, `awaiting_info`, `resolved`, `closed` |
| `created_at` | `timestamptz` | NO | default `now()` |
| `updated_at` | `timestamptz` | NO | default `now()` |

#### `public.evidence_items`

| Column | Type | Null | Default / checks |
|---|---|---|---|
| `id` | `uuid` | NO | `gen_random_uuid()`; PK |
| `report_id` | `uuid` | NO | FK → `reports(id)` (no action) |
| `storage_object_path` | `text` | NO | — |
| `sha256_hex` | `text` | YES | CHECK `NULL` or `^[0-9a-fA-F]{64}$` |
| `mime_type` | `text` | YES | — |
| `size_bytes` | `bigint` | YES | CHECK `NULL` or `>= 0` |
| `created_at` | `timestamptz` | NO | default `now()` |

#### `public.committee_challenges`

| Column | Type | Null | Default / checks |
|---|---|---|---|
| `id` | `uuid` | NO | `gen_random_uuid()`; PK |
| `report_id` | `uuid` | NO | FK → `reports(id)` (no action) |
| `committee_member_ref` | `text` | NO | — |
| `reason_ciphertext` | `text` | NO | — |
| `status` | `text` | NO | default `'pending'`; CHECK `pending`, `accepted`, `rejected`, `reassigned` |
| `decision_note_ciphertext` | `text` | YES | — |
| `created_at` | `timestamptz` | NO | default `now()` |
| `decided_at` | `timestamptz` | YES | — |

#### `public.witness_invitations`

| Column | Type | Null | Default / checks |
|---|---|---|---|
| `id` | `uuid` | NO | `gen_random_uuid()`; PK |
| `report_id` | `uuid` | NO | FK → `reports(id)` (no action) |
| `invitation_token_hash` | `text` | NO | UNIQUE |
| `witness_contact_ciphertext` | `text` | YES | — |
| `status` | `text` | NO | default `'invited'`; CHECK `invited`, `accepted`, `declined`, `expired` |
| `invited_at` | `timestamptz` | NO | default `now()` |
| `responded_at` | `timestamptz` | YES | — |

#### `public.investigation_messages`

| Column | Type | Null | Default / checks |
|---|---|---|---|
| `id` | `uuid` | NO | `gen_random_uuid()`; PK |
| `report_id` | `uuid` | NO | FK → `reports(id)` (no action) |
| `sender_role` | `text` | NO | CHECK `reporter`, `investigator`, `system` |
| `body_ciphertext` | `text` | NO | — |
| `created_at` | `timestamptz` | NO | default `now()` |

#### `public.audit_events`

| Column | Type | Null | Default / checks |
|---|---|---|---|
| `id` | `uuid` | NO | `gen_random_uuid()`; PK |
| `report_id` | `uuid` | NO | FK → `reports(id)` (no action) |
| `event_type` | `text` | NO | — |
| `actor_role` | `text` | NO | — |
| `metadata` | `jsonb` | NO | default `'{}'::jsonb` |
| `previous_hash` | `text` | YES | — |
| `event_hash` | `text` | NO | — |
| `blockchain_tx_hash` | `text` | YES | — |
| `created_at` | `timestamptz` | NO | default `now()` |

#### `public.incident_correlations`

| Column | Type | Null | Default / checks |
|---|---|---|---|
| `id` | `uuid` | NO | `gen_random_uuid()`; PK |
| `report_id_a` | `uuid` | NO | FK → `reports(id)` (no action) |
| `report_id_b` | `uuid` | NO | FK → `reports(id)` (no action) |
| `similarity_score` | `numeric` | YES | CHECK `>= 0 AND <= 1` |
| `rationale_ciphertext` | `text` | YES | — |
| `review_status` | `text` | NO | default `'pending'`; CHECK `pending`, `reviewed`, `dismissed` |
| `created_at` | `timestamptz` | NO | default `now()` |

Additional table constraints observed:

- `incident_correlations`: `UNIQUE (report_id_a, report_id_b)` and `CHECK (report_id_a <> report_id_b)`.
- `reports`: `PRIMARY KEY (id)`, `UNIQUE (public_reference)`.
- `evidence_items`, `committee_challenges`, `witness_invitations`, `investigation_messages`, `audit_events`, `incident_correlations`: `PRIMARY KEY (id)`.
- `witness_invitations`: `UNIQUE (invitation_token_hash)`.
- All FKs reference `reports(id)` with `ON UPDATE NO ACTION` and `ON DELETE NO ACTION` (confirmed `confupdtype='a'`, `confdeltype='a'`).

### 3.3 Indexes

Observed indexes (`pg_indexes`):

- `reports`: `reports_pkey` (unique `id`), `reports_public_reference_key` (unique `public_reference`)
- `evidence_items`: `evidence_items_pkey` (unique `id`)
- `committee_challenges`: `committee_challenges_pkey` (unique `id`)
- `witness_invitations`: `witness_invitations_pkey` (unique `id`), `witness_invitations_invitation_token_hash_key` (unique `invitation_token_hash`)
- `investigation_messages`: `investigation_messages_pkey` (unique `id`)
- `audit_events`: `audit_events_pkey` (unique `id`)
- `incident_correlations`: `incident_correlations_pkey` (unique `id`), `incident_correlations_report_id_a_report_id_b_key` (unique `(report_id_a, report_id_b)`)

Missing FK-covering indexes (confirmed by the performance advisor):

1. `evidence_items(report_id)`
2. `committee_challenges(report_id)`
3. `witness_invitations(report_id)`
4. `investigation_messages(report_id)`
5. `audit_events(report_id)`
6. `incident_correlations(report_id_b)`

`incident_correlations(report_id_a)` is covered by the leading column of the existing unique index; no separate index is required for that FK.

### 3.4 RLS, policies, and grants on existing public tables

- All seven public tables have `relrowsecurity = true`, `relforcerowsecurity = false`, owner `postgres`.
- `pg_policies` for `public` tables returned **no rows**.
- Table ACLs (`aclexplode` of `relacl`):
  - `postgres`: `DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE`
  - `service_role`: same full privilege set
  - `anon` and `authenticated`: **no table privileges**
- Supabase advisors report `rls_enabled_no_policy` (INFO, count 7) for these tables. That is consistent with a service-key-only design: RLS is enabled, no client policies exist, and the backend uses `service_role` after server-side authorization.
- `rls_auto_enable()` is installed in `public` as a `SECURITY DEFINER` event-trigger function attached to event trigger `ensure_rls` (`ddl_command_end`). Advisors warn that `anon`/`authenticated` can execute it via RPC. It is a pre-existing platform helper, not an application table or policy; this audit does not change it. Follow-up review is recommended if the project does not rely on it.
- `service_role` has `rolbypassrls = true` (observed in `pg_roles`), so it can read/write after server-side authorization.
- Default privileges for future tables in `public` depend on the creator: tables owned by `postgres` default to DDL-ish privileges (`MAINTAIN, REFERENCES, TRIGGER, TRUNCATE`) for `anon`/`authenticated` and not DML, while `supabase_admin`-owned defaults include DML for `anon`/`authenticated`/`service_role`. The proposed migration therefore explicitly revokes from `anon`/`authenticated` and grants only DML to `service_role` for every new table, regardless of creator.

### 3.5 `incognito-evidence` Storage bucket and policies

Observed `storage.buckets` row for `id = 'incognito-evidence'`:

| Field | Observed value |
|---|---|
| `id` / `name` | `incognito-evidence` |
| `public` | `false` |
| `file_size_limit` | `10485760` (10 MiB) |
| `allowed_mime_types` | `["image/jpeg", "image/png", "application/pdf", "text/plain"]` |
| `owner` | `null` |
| `created_at` / `updated_at` | `2026-10-10 16:56:01.870188+00` |

This matches `0050_supabase_persistence.sql` and `supabase_repo.py` (`STORAGE_MAX_BYTES = 10 * 1024 * 1024`; same MIME set; `EVIDENCE_MAX_PLAINTEXT = STORAGE_MAX_BYTES - 28`).

Storage RLS/policies:

- `storage.buckets` and `storage.objects`: `relrowsecurity = true`, `relforcerowsecurity = false`, owner `supabase_storage_admin`.
- `pg_policies` for the entire `storage` schema returned **no rows**.
- ACLs on both tables include `anon` and `authenticated` with `DELETE, INSERT, SELECT, UPDATE`, plus `postgres`, `service_role`, and `supabase_storage_admin` with full privileges.
- With RLS enabled and zero policies, non-owner/non-bypass roles are denied by default. The backend uses the server key (`service_role`), which bypasses RLS. No bucket-specific policy is required for the current server-side upload/download path, and no policy change is proposed.

**Observed vs inferred:** the bucket metadata, RLS flags, and absence of policies are observed. Actual upload/download behavior was not tested because this was a read-only audit.

### 3.6 Audit append-only finding

Observed:

- `pg_trigger` returned **no non-internal triggers** on any of the seven public tables.
- `has_table_privilege('service_role', 'public.audit_events', ...)` returned `true` for `UPDATE`, `DELETE`, and `TRUNCATE`.
- `service_role` also has `INSERT`, `SELECT`, and other privileges on `audit_events`.

`backend/app/core/supabase_audit.py` states that the service role has no `UPDATE` on `audit_events` and that anchors are appended rather than updating prior rows. The live grants do not enforce that statement. The proposed migration adds an additive trigger guard (Part C) without dropping or rewriting anything.

### 3.7 Installed extensions

`pg_extension` reported these installed extensions:

| Extension | Version | Schema |
|---|---|---|
| `pg_stat_statements` | `1.11` | `extensions` |
| `pgcrypto` | `1.3` | `extensions` |
| `plpgsql` | `1.0` | `pg_catalog` |
| `supabase_vault` | `0.3.1` | `vault` |
| `uuid-ossp` | `1.1` | `extensions` |

`gen_random_uuid()` is used as the default for UUID primary keys and works on the live PostgreSQL 17.11 instance. No extension is missing for the audited schema.

## 4. Comparison against 0050 and `SupabaseRepository`

### 4.1 What 0050 creates

`backend/migrations/0050_supabase_persistence.sql` is **verification-only**. It contains a `DO` block that checks required columns and the private bucket; it creates no tables and performs no DDL/DML. Therefore:

- All seven canonical tables are pre-existing tables; none are “0050-created”.
- Every column required by the 0050 check is present live.
- The 0050 bucket check (`incognito-evidence`, `public = false`) passes based on the observed bucket row.
- `report_workflow` is proposed in `0051_report_workflow.sql`, not 0050, and is absent live.

### 4.2 `SupabaseRepository` / `SupabaseAuditRepository` field matrix

| Operation | Table and fields read/written | Live result | Notes |
|---|---|---|---|
| `save_report` — canonical row | `reports`: `id`, `public_reference`, `category`, `summary_ciphertext`, `description_ciphertext`, `severity`, `status`, `updated_at` (upsert on `id`) | All columns exist | `created_at` omitted by repo; live default `now()` covers it. `severity`/`status` CHECKs match `severity_value()` / `report_status()`. `summary_ciphertext` is nullable live but repo always writes a value. |
| `save_report` — workflow row | `report_workflow`: `report_id`, `lifecycle_stage`, `token_hash`, `state_ciphertext`, `updated_at` (upsert on `report_id`) | **Table absent** | Blocking mismatch. `reports` upsert runs first, then this write fails. No transaction spans the two PostgREST calls, so an inferred risk is an orphan `reports` row after a 503; retries still fail at the workflow write. |
| `load` — reports | `reports`: `id`, `public_reference`, `category`, `severity`, `status`, `created_at` | All columns exist | No mismatch. |
| `load` — workflow | `report_workflow`: `report_id`, `lifecycle_stage`, `token_hash`, `state_ciphertext` | **Table absent** | `rows()` catches the read failure, records a problem, and `add_report()` skips reports with no workflow state. Reports are not loaded with invented workflow data. |
| `save_evidence` — upload | Storage bucket `incognito-evidence`, path `reports/{report_id}/{evidence_id}`, `upsert: "false"`, content-type from `mime` | Bucket exists and matches limits/MIME set | Observed metadata only; upload not tested. |
| `save_evidence` — metadata | `evidence_items`: `id`, `report_id`, `storage_object_path`, `sha256_hex`, `mime_type`, `size_bytes`, `created_at` | All columns exist | `sha256_hex` regex matches lowercase 64-hex output; `size_bytes >= 0`; nullable columns are always populated by repo. |
| `evidence_content` — download | Storage bucket `incognito-evidence` | Bucket exists | Observed metadata only; download/decryption not tested. |
| `load` — evidence | `evidence_items`: `id`, `report_id`, `storage_object_path`, `sha256_hex`, `mime_type`, `size_bytes` | All columns exist | No mismatch; `created_at` is not selected. |
| `save_challenge` | `committee_challenges`: `id`, `report_id`, `committee_member_ref`, `reason_ciphertext`, `status`, `decision_note_ciphertext`, `decided_at` (upsert on `id`) | All columns exist | `status` CHECK matches `challenge_status()`: `pending`, `accepted`, `rejected`, `reassigned`. `created_at` uses live default. |
| `load` — challenges | `committee_challenges`: `id`, `report_id`, `committee_member_ref`, `reason_ciphertext`, `status`, `decision_note_ciphertext`, `decided_at` | All columns exist | No mismatch. |
| `save_invitation` | `witness_invitations`: `id`, `report_id`, `invitation_token_hash`, `witness_contact_ciphertext`, `status`, `invited_at`, `responded_at` (upsert on `id`) | All columns exist | `invitation_token_hash` unique; `status` CHECK matches `WITNESS_STATUS` (`invited`, `accepted`, `declined`, `expired`). `witness_contact_ciphertext` nullable live but always written. |
| `load` — invitations | `witness_invitations`: `id`, `report_id`, `invitation_token_hash`, `witness_contact_ciphertext`, `status`, `invited_at`, `responded_at` | All columns exist | No mismatch. |
| `insert_message` | `investigation_messages`: `id`, `report_id`, `sender_role`, `body_ciphertext`, `created_at` | All columns exist | `sender_role` CHECK matches `SENDER_ROLE`: `reporter`, `investigator`, `system`. |
| `load` — messages | `investigation_messages`: `id`, `report_id`, `sender_role`, `body_ciphertext`, `created_at` ordered by `created_at` | All columns exist | No mismatch. |
| `save_correlation` | `incident_correlations`: `id`, `report_id_a`, `report_id_b`, `similarity_score`, `rationale_ciphertext`, `review_status` (upsert on `report_id_a,report_id_b`) | All columns and unique constraint exist | `UNIQUE (report_id_a, report_id_b)` exists; `CHECK (report_id_a <> report_id_b)` matches `ordered_pair()`/self-correlation guard; `review_status` CHECK matches `pending`; score CHECK enforces `0..1`. |
| `SupabaseAuditRepository` load | `audit_events`: `report_id`, `event_type`, `metadata`, `previous_hash`, `event_hash`, `blockchain_tx_hash` | All columns exist | Matches `_load_row()` expectations (`metadata` JSON with `seq`, `salt`, `commitment`, `envelope`, or anchor fields). |
| `SupabaseAuditRepository.append` | `audit_events`: `report_id`, `event_type`, `actor_role`, `metadata`, `previous_hash`, `event_hash` | All columns exist | `actor_role` is `"system"`; defaults cover `id`/`created_at`. |
| `SupabaseAuditRepository.save_anchor` | `audit_events`: adds `blockchain_tx_hash` | All columns exist | Nullable `blockchain_tx_hash` is set to `NULL` for offline test-chain anchors. |
| Audit immutability | `audit_events` grants/triggers | **No append-only trigger; `service_role` has UPDATE/DELETE/TRUNCATE** | Contradicts the module comment and 0050 append-only intent. Proposed Part C trigger addresses it. |

### 4.3 Mismatch classification

**Observed schema mismatches:**

1. `public.report_workflow` is missing entirely. This blocks `SupabaseRepository.save_report()` and prevents `load()` from reconstructing reports with workflow state.
2. Six FK-covering indexes are absent (advisor `unindexed_foreign_keys`, INFO).
3. `audit_events` has no non-internal triggers and grants `service_role` UPDATE/DELETE/TRUNCATE, despite append-only intent.
4. No live tables exist for staff identities, staff invitations, or enrollment grants; the application uses `InMemoryIdentityRepository`.

**Not mismatches:**

- Every column read/written by `SupabaseRepository` on the seven existing canonical tables exists with compatible types.
- `reports` and child-table CHECK constraints match the app’s mappings.
- `incident_correlations` unique pair and self-pair CHECK exist.
- Storage bucket privacy, size limit, and MIME allow-list match the backend constants.
- RLS is enabled on all existing public tables with no policies; `anon`/`authenticated` have no public-table grants. This is deny-by-default for clients, not a policy conflict.
- `0040_chain.sql` defines different `audit_events`/chain tables (`case_id`, `seq`, `payload`, etc.); those tables/columns are absent live. `SupabaseAuditRepository` uses the canonical `audit_events` shape above, so 0040 is not the active contract. Blockchain-owned tables were not modified or proposed here.

**Inferred operational effects (not directly exercised in the read-only audit):**

- A report submission with Supabase configured would upsert `reports`, fail on the missing `report_workflow` write, roll back in-memory state, and return 503 `persistence_failed`; the already-written `reports` row would remain because the two writes are separate HTTP calls.
- On startup, `load()` would report `report_workflow: could not be read`, then `reports: N without workflow state (migration 0051?) not loaded`; `reports` itself is reachable, so the store would not be marked down, but no workflow records would load.
- Because `list_tables` reported 0 rows on all seven tables, no existing report content was observed to be affected; this was not validated by reading content rows.

## 5. Proposed additive migration

**File:** `backend/migrations/0052_supabase_reconciliation_proposal.sql` (proposal only; not applied).

The SQL file contains detailed comments for every table, column, constraint, index, FK, RLS setting, grant, and trigger. Summary:

### Part A — `public.report_workflow`

Creates the table if absent with:

- `report_id uuid primary key references public.reports(id) on delete restrict`
- `lifecycle_stage text not null` CHECK matching the exact `REPORT_STATUS` keys
- `token_hash text not null` CHECK `^[0-9a-f]{64}$`
- `state_ciphertext text not null`
- `updated_at timestamptz not null default now()`

RLS is enabled, no policies are created, `anon`/`authenticated` are revoked, and `service_role` receives `SELECT, INSERT, UPDATE, DELETE`. The PK covers lookup by `report_id`; no additional index is needed. The definition is idempotent with `0051_report_workflow.sql` (`create table if not exists`) and does not modify 0051.

### Part B — missing FK indexes

Adds non-unique, idempotent indexes:

- `evidence_items(report_id)`
- `committee_challenges(report_id)`
- `witness_invitations(report_id)`
- `investigation_messages(report_id, created_at)`
- `audit_events(report_id)`
- `incident_correlations(report_id_b)`

No existing constraint or index is dropped. On a populated project, these should be scheduled appropriately or created with `CREATE INDEX CONCURRENTLY` outside a transaction.

### Part C — additive audit append-only guard

Creates `public.audit_events_append_only()` (raises `% is append-only`) and, using idempotent `DO` checks against `pg_trigger`, adds:

- `audit_events_append_only`: `BEFORE UPDATE OR DELETE` row trigger
- `audit_events_no_truncate`: `BEFORE TRUNCATE` statement trigger

No trigger or grant is dropped; existing append/select behavior is unchanged. The trigger blocks mutation attempts by `service_role` and other non-owner roles. If an owner-level maintenance bypass is ever required, it must be an explicit change-controlled owner/superuser action.

### Part D — proposed identity persistence tables

Adds `staff_identities`, `staff_invitations`, and `enrollment_grants` (see open decisions below). Each table has RLS enabled, no policies, `anon`/`authenticated` revoked, and only `service_role` DML granted. No existing table is changed.

### Deployment prerequisites and verification

1. Obtain review/approval from Deon before applying.
2. Back up/snapshot the project.
3. Run as owner/migration role (`postgres`), not as `anon`, `authenticated`, or the app server key.
4. Confirm whether 0051 was applied; Part A is a no-op if it was, but adds the service-role grant if needed.
5. Apply in a controlled window; the audited tables currently report 0 rows, so index creation should be quick.
6. Re-run the read-only 0050 verification block; confirm `report_workflow` exists, RLS is enabled on new tables, and advisors no longer flag the six unindexed FKs.
7. Verify `service_role` DML on new tables and that `anon`/`authenticated` have no table privileges.
8. Do not apply from this audit session.

## 6. Open decisions

### (a) Staff/identity and invitation persistence

**Current state:** `backend/app/repositories/identity.py` defines `StaffRecord`, `StaffInvitationRecord`, and `EnrollmentGrantRecord`, but only `InMemoryIdentityRepository` exists. `application.py` creates an in-memory repository and seeds development staff; there are no live Supabase tables for these records.

**Proposed schema (Part D of 0052):**

- `public.staff_identities`
  - `staff_id text primary key` (1–64 chars)
  - `auth_subject text not null unique` (1–200 chars; verified Supabase Auth `sub`)
  - `name text not null` (1–120 chars)
  - `role text not null` CHECK in `hr_reviewer`, `assigned_investigator`, `committee_member`, `independent_reviewer`, `administrator`
  - `title text not null default ''` (≤160 chars)
  - `department text not null default ''` (≤160 chars)
  - `created_at`, `updated_at` timestamptz defaults
- `public.staff_invitations`
  - `invitation_id text primary key` (1–64 chars)
  - `token_hash text not null unique` CHECK 64 lowercase hex
  - `staff_id text not null` (1–64 chars; target id, indexed)
  - `name`, `role`, `title`, `department` snapshots (same bounds/role allow-list)
  - `invited_email text` optional (3–320 chars when present)
  - `bound_auth_subject text` optional (1–200 chars)
  - `created_at`, `expires_at timestamptz not null` with `expires_at > created_at`
  - `used_at timestamptz` nullable
  - `used_by_auth_subject text` nullable; CHECK both `used_at` and `used_by_auth_subject` are null or both are non-null; if `bound_auth_subject` is set, it must equal `used_by_auth_subject`
- `public.enrollment_grants`
  - `grant_id text primary key` (1–64 chars)
  - `token_hash text not null unique` CHECK 64 lowercase hex
  - `employee_ref text not null` (1–64 chars; indexed)
  - `role text not null default 'employee'` CHECK `role = 'employee'`
  - `created_at`, `expires_at` with `expires_at > created_at`
  - `used_at timestamptz` nullable

**Rationale and boundaries:**

- Only SHA-256 token hashes are stored; plaintext tokens remain return-once secrets.
- Roles are constrained at the DB boundary to the five `STAFF_ROLES`; enrollment grants cannot mint staff roles.
- No FK from `staff_invitations.staff_id` to `staff_identities.staff_id` is proposed because the staff identity row is created on successful acceptance; the invitation intentionally precedes provisioning. `staff_id` is indexed for lookup/audit. If the team prefers pre-provisioning a pending staff row at invitation time, that would require an explicit active/pending status and is a separate decision.
- No FK to `auth.users` is proposed: Supabase Auth manages that schema, and an invitee may not have an Auth user at invitation time. `auth_subject` is stored as unique text to accommodate Supabase UUID subjects and development-only token subjects.
- A database-backed `IdentityRepository` implementation is out of scope for this task and was not added.

### (b) Binding a staff invitation to the invitee’s verified Supabase Auth `sub`

**Current behavior / gap:**

- `POST /hr/staff-invitations` creates `StaffInvitationRecord` with `subject = body.staff_id` (`backend/app/stub/hr.py`).
- `POST /hr/onboarding/accept` is marked `public=True`; it consumes the token without verifying a Bearer JWT and copies `record.subject` into `StaffRecord.subject`.
- `resolve_staff()` first looks up `get_staff_by_subject(claims["sub"])`, then falls back to `get_staff(subject)`; role must match the token’s verified role claim.
- Consequently the stored `subject` is not proven to be the invitee’s verified Supabase Auth `sub`; it is just the inviter-supplied `staff_id`. A production Supabase Auth `sub` is normally a UUID, so a human-readable `staff_id` such as `usr_...` may not authenticate at all, and the onboarding acceptance itself does not bind the consumed invitation to a verified identity.

**Proposed binding model (schema in Part D):**

1. `staff_identities.auth_subject` is `NOT NULL UNIQUE`: every provisioned staff record is bound to exactly one verified Supabase Auth `sub`.
2. `staff_invitations.bound_auth_subject` is optional. If HR knows the invitee’s Supabase Auth `sub` at invitation time, store it; acceptance must require `claims["sub"] == bound_auth_subject`.
3. `staff_invitations.invited_email` is optional. If supplied, onboarding should also require a verified email claim matching it (application-level check; the DB stores the expected email only).
4. `staff_invitations.used_by_auth_subject` is required whenever `used_at` is set. On acceptance, the backend must:
   - require and verify a Bearer JWT using the existing `verify_staff_token` path;
   - extract `claims["sub"]` (and verified email if `invited_email` is used);
   - look up the unused, unexpired invitation by `token_hash`;
   - enforce `bound_auth_subject` and/or `invited_email` match if present;
   - atomically mark `used_at` and `used_by_auth_subject = claims["sub"]`;
   - create `staff_identities` with `auth_subject = claims["sub"]` and the role/name/title/department from the invitation, never from the request body;
   - reject if `auth_subject` is already bound to another staff record.
5. `resolve_staff` should resolve by verified `auth_subject` only; the `get_staff(subject)` fallback should not be used for production authentication.
6. Development-only tokens remain gated to `APP_ENV=development` and the existing dev-token path; production must reject the dev signing secret.

**Decision still needed from Deon:** whether to require `invited_email` and/or `bound_auth_subject` at invitation creation (strongest: bind at creation to known `sub`; practical: require verified email match plus accept-time `sub` capture). The proposed schema supports both without changing existing tables.

## 7. Assumptions and unverified items

- The audit was strictly metadata-only; no report, message, evidence, audit, notebook, or log content rows were read. `rows: 0` came from MCP `list_tables`; `pg_class.reltuples` was `-1` (not analyzed).
- No write/DDL/DML operation was tested; read-only enforcement was proven by the session settings, not by attempting a write.
- Supabase Auth users, JWT claims, JWKS, email verification, and the actual runtime `service_role` key configuration were not inspected. The invitation binding proposal is a schema proposal only; no application code was changed.
- Storage upload/download/encryption round-trips were not exercised; only bucket metadata, RLS flags, ACLs, and policy absence were inspected.
- `rls_auto_enable()` / `ensure_rls` is a pre-existing platform helper. Its SECURITY DEFINER advisor warnings were observed but not changed; follow-up review is recommended.
- The `0040_chain.sql` tables are absent live and are owned by the blockchain track; they were not modified or included in the proposed migration. `0040` is not the schema used by `SupabaseAuditRepository`.
- No secrets, OAuth tokens, credentials, or `.env` contents were printed, logged, or committed.

## 8. Appendix: exact read-only queries executed

### 8.1 MCP metadata calls

- `opencode-cli mcp list`
- `get_project_url({})`
- `list_branches({})`
- `list_tables({ "schemas": ["public"], "verbose": true })`
- `list_extensions({})`
- `list_migrations({})`
- `get_advisors({ "type": "security" })`
- `get_advisors({ "type": "performance" })`
- `get_advisors({ "type": "health" })`
- `get_issues({ "type": "all", "severity": "info" })`
- `search_docs({ "graphql_query": "{ searchDocs(query: \"MCP server read-only mode read_only=true execute_sql blocked\", limit: 10) { nodes { title href content } } }" })`

### 8.2 Session/read-only proof

```sql
select current_user as current_user,
       current_database() as current_database,
       current_setting('transaction_read_only') as transaction_read_only,
       current_setting('default_transaction_read_only') as default_transaction_read_only,
       current_setting('server_version') as server_version;
```

### 8.3 Presence check for missing tables

```sql
select to_regclass('public.report_workflow') as report_workflow,
       to_regclass('public.staff_identities') as staff_identities,
       to_regclass('public.staff_invitations') as staff_invitations,
       to_regclass('public.enrollment_grants') as enrollment_grants,
       to_regclass('public.zk_members') as zk_members,
       to_regclass('public.zk_nullifiers') as zk_nullifiers,
       to_regclass('public.audit_anchors') as audit_anchors;
```

### 8.4 Columns

```sql
select table_name, ordinal_position, column_name, data_type, udt_name,
       is_nullable, column_default, is_identity
from information_schema.columns
where table_schema = 'public'
  and table_name in (
      'reports', 'evidence_items', 'committee_challenges', 'witness_invitations',
      'investigation_messages', 'audit_events', 'incident_correlations', 'report_workflow'
  )
order by table_name, ordinal_position;
```

### 8.5 Constraints, FKs, and delete/update actions

```sql
select c.relname as table_name, con.conname, con.contype,
       pg_get_constraintdef(con.oid) as definition,
       (select string_agg(a.attname, ',' order by k.ord)
        from unnest(con.conkey) with ordinality k(attnum, ord)
        join pg_attribute a on a.attrelid = con.conrelid and a.attnum = k.attnum) as columns,
       ft.relname as ref_table,
       (select string_agg(fa.attname, ',' order by k.ord)
        from unnest(con.confkey) with ordinality k(attnum, ord)
        join pg_attribute fa on fa.attrelid = con.confrelid and fa.attnum = k.attnum) as ref_columns,
       con.confupdtype, con.confdeltype
from pg_constraint con
join pg_class c on c.oid = con.conrelid
join pg_namespace n on n.oid = c.relnamespace
left join pg_class ft on ft.oid = con.confrelid
where n.nspname = 'public'
  and c.relname in (
      'reports', 'evidence_items', 'committee_challenges', 'witness_invitations',
      'investigation_messages', 'audit_events', 'incident_correlations', 'report_workflow'
  )
order by c.relname, con.contype, con.conname;
```

### 8.6 Indexes

```sql
select tablename, indexname, indexdef
from pg_indexes
where schemaname = 'public'
  and tablename in (
      'reports', 'evidence_items', 'committee_challenges', 'witness_invitations',
      'investigation_messages', 'audit_events', 'incident_correlations', 'report_workflow'
  )
order by tablename, indexname;
```

### 8.7 RLS flags and ownership

```sql
select c.relname as table_name,
       c.relrowsecurity as rls_enabled,
       c.relforcerowsecurity as force_rls,
       pg_get_userbyid(c.relowner) as owner
from pg_class c
join pg_namespace n on n.oid = c.relnamespace
where n.nspname = 'public'
  and c.relkind = 'r'
  and c.relname in (
      'reports', 'evidence_items', 'committee_challenges', 'witness_invitations',
      'investigation_messages', 'audit_events', 'incident_correlations', 'report_workflow'
  )
order by c.relname;
```

### 8.8 Policies (public and storage)

```sql
select schemaname, tablename, policyname, permissive, roles, cmd, qual, with_check
from pg_policies
where schemaname = 'public'
  and tablename in (
      'reports', 'evidence_items', 'committee_challenges', 'witness_invitations',
      'investigation_messages', 'audit_events', 'incident_correlations', 'report_workflow'
  )
order by tablename, policyname;
```

```sql
select schemaname, tablename, policyname, permissive, roles, cmd, qual, with_check
from pg_policies
where schemaname = 'storage'
  and tablename in ('objects', 'buckets')
order by tablename, policyname;
```

```sql
select schemaname, tablename, policyname, permissive, roles, cmd, qual, with_check
from pg_policies
where schemaname = 'storage'
order by tablename, policyname;
```

### 8.9 Table ACLs

```sql
select n.nspname as schema, c.relname as table_name,
       coalesce(r.rolname, 'PUBLIC') as grantee,
       string_agg(a.privilege_type, ',' order by a.privilege_type) as privileges
from pg_class c
join pg_namespace n on n.oid = c.relnamespace
cross join lateral aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a
left join pg_roles r on r.oid = a.grantee
where n.nspname in ('public', 'storage')
  and c.relname in (
      'reports', 'evidence_items', 'committee_challenges', 'witness_invitations',
      'investigation_messages', 'audit_events', 'incident_correlations', 'report_workflow',
      'objects', 'buckets'
  )
group by n.nspname, c.relname, coalesce(r.rolname, 'PUBLIC')
order by n.nspname, c.relname, grantee;
```

### 8.10 Triggers

```sql
select c.relname as table_name, t.tgname, pg_get_triggerdef(t.oid) as definition, t.tgenabled
from pg_trigger t
join pg_class c on c.oid = t.tgrelid
join pg_namespace n on n.oid = c.relnamespace
where n.nspname = 'public'
  and c.relname in (
      'reports', 'evidence_items', 'committee_challenges', 'witness_invitations',
      'investigation_messages', 'audit_events', 'incident_correlations', 'report_workflow'
  )
  and not t.tgisinternal
order by c.relname, t.tgname;
```

### 8.11 Extensions

```sql
select e.extname, e.extversion, n.nspname as schema
from pg_extension e
join pg_namespace n on n.oid = e.extnamespace
order by e.extname;
```

### 8.12 Storage bucket metadata and RLS

```sql
select id, name, public, file_size_limit, allowed_mime_types, owner, created_at, updated_at
from storage.buckets
where id = 'incognito-evidence';
```

```sql
select c.relname, c.relrowsecurity, c.relforcerowsecurity
from pg_class c
join pg_namespace n on n.oid = c.relnamespace
where n.nspname = 'storage'
  and c.relname in ('objects', 'buckets')
order by c.relname;
```

### 8.13 Public functions and event triggers

```sql
select p.proname, pg_get_function_identity_arguments(p.oid) as args, p.prosecdef as security_definer
from pg_proc p
join pg_namespace n on n.oid = p.pronamespace
where n.nspname = 'public'
order by p.proname;
```

```sql
select evtname, evtevent, evtfoid::regprocedure as function, evtenabled
from pg_event_trigger
order by evtname;
```

```sql
select pg_get_functiondef(p.oid) as definition
from pg_proc p
join pg_namespace n on n.oid = p.pronamespace
where n.nspname = 'public' and p.proname = 'rls_auto_enable';
```

### 8.14 Privilege and row-estimate metadata

```sql
select n.nspname as schema, c.relname, c.reltuples::bigint as estimated_rows
from pg_class c
join pg_namespace n on n.oid = c.relnamespace
where n.nspname = 'public' and c.relkind = 'r'
order by c.relname;
```

```sql
select has_table_privilege('anon', 'public.reports', 'select') as anon_reports_select,
       has_table_privilege('authenticated', 'public.reports', 'select') as auth_reports_select,
       has_table_privilege('service_role', 'public.reports', 'select') as service_reports_select,
       has_table_privilege('service_role', 'public.audit_events', 'update') as service_audit_update,
       has_table_privilege('service_role', 'public.audit_events', 'delete') as service_audit_delete,
       has_table_privilege('service_role', 'public.audit_events', 'truncate') as service_audit_truncate;
```

```sql
select n.nspname as schema, pg_get_userbyid(d.defaclrole) as owner,
       d.defaclobjtype as objtype, coalesce(r.rolname, 'PUBLIC') as grantee,
       string_agg(a.privilege_type, ',' order by a.privilege_type) as privileges
from pg_default_acl d
join pg_namespace n on n.oid = d.defaclnamespace
cross join lateral aclexplode(d.defaclacl) a
left join pg_roles r on r.oid = a.grantee
where n.nspname = 'public'
group by n.nspname, d.defaclrole, d.defaclobjtype, coalesce(r.rolname, 'PUBLIC')
order by objtype, grantee;
```

```sql
select rolname, rolsuper, rolbypassrls, rolcanlogin
from pg_roles
where rolname in ('service_role', 'anon', 'authenticated', 'supabase_read_only_user', 'postgres')
order by rolname;
```

```sql
select n.nspname as schema, c.relname, c.relkind, c.relrowsecurity, c.relforcerowsecurity
from pg_class c
join pg_namespace n on n.oid = c.relnamespace
where n.nspname in ('public', 'storage')
  and c.relkind in ('r', 'p', 'v', 'm')
  and c.relname not in ('buckets', 'objects')
order by n.nspname, c.relname;
```

```sql
select n.nspname as schema, c.relname, pg_get_userbyid(c.relowner) as owner,
       c.relkind, c.relrowsecurity, c.relforcerowsecurity
from pg_class c
join pg_namespace n on n.oid = c.relnamespace
where n.nspname in ('public', 'storage')
  and c.relname in (
      'reports', 'evidence_items', 'committee_challenges', 'witness_invitations',
      'investigation_messages', 'audit_events', 'incident_correlations', 'report_workflow',
      'buckets', 'objects'
  )
order by n.nspname, c.relname;
```
