# Database Live-Verification Review Response

- **Date:** 2026-12-23
- **Branch:** `feat/db-live-verification` (based on `6eead8f`)
- **Live project:** single Supabase project `mmshnhvvxujzbkehooqo` (same project audited in `docs/db-reconciliation.md`)
- **Change scope in this response:** live read-only verification, this response document, and gated live integration tests only. No migration was applied, no applied migration file was edited, no live data was mutated, and no cleanup/destructive test was performed.

## 1. Constraints, safety gates, and approval boundaries

- No `force-push`, `reset --hard`, branch deletion, or merge into `main` was performed. `blockchain/`, `mobile/`, and `feat/supabase-persistence` were left untouched.
- No secrets, credentials, or `.env` contents were printed or committed. Only missing environment-variable names are reported.
- Live database access was read-only: metadata/catalog queries only. The live MCP session was voluntarily restricted to read-only SQL even though its displayed `transaction_read_only` session flag was `off`; no DML/DDL was sent.
- Applied migration files were not edited. The live `0053` defect requires a **new** migration numbered `0056` or higher and is pending explicit approval (`"go"`) after the full SQL is presented.
- No cleanup SQL, `TRUNCATE`, broad delete, or destructive audit test (`UPDATE`/`DELETE`/`TRUNCATE` against `audit_events`) was executed.
- Integration tests that would write to the live project are gated and **skipped locally** because no live Supabase/encryption/direct-DB environment is configured in this workspace.

## 2. Provenance and unrecovered original context

The following items could not be recovered from the repository or the available conversation checkpoint and are **not fabricated**:

- The original **10 STEP 1 questions** are not present in the repository or checkpoint; only the work items A–D and reconstruction rules are available. They are therefore not reproduced or answered by invented wording.
- The exact original **M1–M11** and **"Low"** finding wording from the earlier review prompt was not recovered. The M1–M11 table in §8 below is explicitly sourced from the repository's existing issue register, `docs/db-reconciliation.md:756-766`; it is a mapping of that register, not a claim to quote the missing prompt verbatim.
- The prompt-supplied finding labels available in the checkpoint are **C1 Enrollment anonymity, C2 Invitation binding, H1 Atomic accept, H2 Role source, H3 Audit guard + chain forks, H4 Offboarding** (mapped in §7). Note that `docs/db-reconciliation.md:750-755` uses a different C1–H4 ID scheme; both schemes are called out explicitly to avoid conflation.
- The missing original "Low" list is not reconstructed. Only evidenced low-severity/INFO observations actually captured are recorded in §8.2.

## 3. Git history repair and baseline (Task A)

- A3 repair was selected: `feat/backend-auth-consolidation` was fast-forwarded from `34cc3b2` to `6eead8f` and pushed normally (no conflict, no force). `feat/db-live-verification` was created at `6eead8f`.
- Earlier baseline execution (before adding integration tests):
  - Backend: `223 passed, 11 skipped`
  - Web: TypeScript (`tsc`) and Vite build succeeded
  - OpenAPI contract check: passed
- No existing backend code, blockchain code, mobile code, or open PR was modified as part of this response.

## 4. Live applied migrations compared with repository (Task B1)

Live `supabase_migrations.schema_migrations` contained exactly three applied rows, all matching the canonical sequence documented in `docs/db-reconciliation.md:768-784`:

| Applied version | Applied name | Repository file |
|---|---|---|
| `20261221171515` | `incognito_0053_supabase_reconciliation` | `backend/migrations/0053_supabase_reconciliation.sql` |
| `20261221171616` | `incognito_0054_private_identity` | `backend/migrations/0054_private_identity.sql` |
| `20261221171621` | `incognito_0055_chain_persistence` | `backend/migrations/0055_chain_persistence.sql` |

MD5 comparison of live stored migration SQL against repository migration bytes produced by the read-only inspection:

| Migration | Repository MD5 | Live stored MD5 | Result |
|---|---|---|---|
| `0053` | `735b3ebf8aa6a690f5dd59b6cd65457` | `9bd37e6f7b8e30ce2f9dda7f6b583999` | **Drift: 3 lines** |
| `0054` | `a1946fb369b5d37e80784324e5d0ffd2` | `a1946fb369b5d37e80784324e5d0ffd2` | Match |
| `0055` | `c00d6218e737ce402e15c97fe626974f` | `c00d6218e737ce402e15c97fe626974f` | Match |

### 4.1 `0053` live drift and critical defect

The three differing lines in live stored `0053` are:

1. Line 165: comment text difference only.
2. Line 209: comment capitalization difference (`Head` vs `head`) only.
3. **Line 235: critical function-name difference.** The repository file has the correct `hashtextextended(p_report_id::text, 0)` at `backend/migrations/0053_supabase_reconciliation.sql:235`, while the live stored function body has `hashtexttextended(p_report_id::text, 0)`.

PostgreSQL provides `pg_catalog.hashtextextended(text, bigint)`, not `hashtexttextended`. Consequently the live `public.append_audit_event(...)` function cannot execute its advisory-lock statement and will fail at runtime when invoked. This is a **static/catalog conclusion from the stored SQL and PostgreSQL function catalog**; it was not executed live in this read-only session, so no runtime error trace is claimed.

Impact:

- The backend writes every audit event and anchor through `append_audit_event` (`backend/app/core/supabase_audit.py:60-86`, `99-108`), which maps any RPC failure to `PersistenceError` (`backend/app/core/supabase_repo.py:139-147`). Audit appends/anchors therefore cannot succeed against the current live function until corrected.
- The defect is in the history table, so the applied migration file must not be edited. A proposed new migration `0056` is presented with this response for explicit approval and has not been created or applied (`§11`).
- No live audit row was written during verification; no cleanup is required for this finding.

## 5. Live schema, privileges, security catalog, and advisors (Task B2–B6)

All observations below were captured by read-only live catalog queries during Task B; no row content was read and no live row was changed.

### 5.1 Tables and row inventory

- **`public` (10 tables):** `reports`, `report_workflow`, `evidence_items`, `committee_challenges`, `witness_invitations`, `investigation_messages`, `audit_events`, `incident_correlations`, `zk_members`, `zk_nullifiers`.
- **`incognito_private` (3 tables):** `staff_identities`, `staff_invitations`, `enrollment_grants`.
- All 13 tables existed and had **0 rows**, and `storage.objects` also had **0 rows**, at the time of the inspection. The integration-test pre-flight gate re-checks this before any future live run.
- Every one of the 13 tables had **RLS enabled**; `relforcerowsecurity` was false; tables were owned by `postgres`.
- There were **zero RLS policies** in `public`, `incognito_private`, and `storage`; this is the intentional deny-by-default posture for client roles.

### 5.2 Privilege model observed

- `service_role`:
  - `audit_events`: `INSERT`, `SELECT` only (no `UPDATE`/`DELETE`/`TRUNCATE`/`REFERENCES`/`TRIGGER`/`MAINTAIN`).
  - `report_workflow`: `INSERT`, `SELECT`, `UPDATE`.
  - Other canonical public tables: `SELECT`, `INSERT`, `UPDATE`, `DELETE`.
  - `zk_members`, `zk_nullifiers`, and all three `incognito_private` tables: only the `postgres` owner ACL; no `service_role` grants.
- `anon` and `authenticated`: no table privileges on canonical/private/chain tables.
- `incognito_private` schema: only `postgres` had `CREATE`/`USAGE`; no `service_role`, `anon`, or `authenticated` access.
- Non-internal triggers on `audit_events` were exactly two, both enabled (`tgenabled = 'O'`):
  - `audit_events_append_only` (`BEFORE UPDATE OR DELETE`, per row)
  - `audit_events_no_truncate` (`BEFORE TRUNCATE`, per statement)
- Storage bucket `incognito-evidence` was private (`public = false`), `file_size_limit = 10485760` (10 MiB), and `allowed_mime_types = [image/jpeg, image/png, application/pdf, text/plain]`, with no Storage policies.
- Default ACLs:
  - `postgres`-owned defaults in `public` were tightened to only `postgres` (no broad client grants).
  - Platform `supabase_admin` defaults in `public` remain broad for `anon`/`authenticated`/`service_role`; these cannot be altered as `postgres` and remain a documented residual risk (`docs/db-reconciliation.md:823-833`).

### 5.3 RPC reachability

All 11 public RPCs were verified live to be `SECURITY DEFINER` with `search_path = pg_catalog`, executable by `service_role` only (`anon_exec = false`, `auth_exec = false`, `svc_exec = true`):

`append_audit_event`, `save_report_atomic`, `resolve_staff_identity`, `get_staff_identity`, `save_staff_identity`, `set_staff_disabled`, `create_staff_invitation`, `revoke_staff_invitation`, `accept_staff_invitation`, `create_enrollment_grant`, `consume_enrollment_grant`.

The integration catalog test in `backend/tests/integration/test_live_security_catalog.py:93-122` asserts these properties (plus trigger state) when live credentials are supplied.

### 5.4 Security/performance advisors observed

- Security:
  - `rls_enabled_no_policy` — INFO count **13** (expected: all app tables have RLS enabled and no client policies because access is service-role/RPC mediated).
  - `anon_security_definer_function_executable` — WARN count **1**.
  - `authenticated_security_definer_function_executable` — WARN count **1**.
  - The single warned function is the pre-existing platform helper `public.rls_auto_enable()` attached to the platform `ensure_rls` event trigger; it pins `search_path=pg_catalog`. It is intentionally left intact per `docs/db-reconciliation.md:760` and `823-833`.
- Performance:
  - `unused_index` — INFO count **6**; informational because the canonical tables are empty/near-empty and indexes are required by FK/constraint protection.

No new advisor warning was introduced by this response.

## 6. Backend persistence mapping against live schema

- **Atomic report + workflow save:** `SupabaseRepository.save_report` calls the `save_report_atomic` RPC (`backend/app/core/supabase_repo.py:167-199`); the live RPC is security-definer/service-role-only and maps both tables in one transaction (migration definition `backend/migrations/0053_supabase_reconciliation.sql:311-359`).
- **Evidence/storage:** `save_evidence`/`evidence_content` encrypt bytes with AES-GCM, upload to `reports/<report_row_id>/<evidence_id>`, and record metadata (`backend/app/core/supabase_repo.py:203-235`). Live bucket privacy, size, and MIME allow-list match the constants.
- **Messages, challenges, invitations, correlations:** canonical columns and row-id mappings match the live columns (`backend/app/core/supabase_repo.py:237-300`), with relationships/FKs verified live.
- **Startup load:** `load()` reconstructs reports/workflow/evidence/messages/challenges/invitations, isolates unreadable records, and marks reports down only when the reports table itself is unreachable (`backend/app/core/supabase_repo.py:302-407`).
- **Identity/private schema:** migration `0054` creates `incognito_private` tables/RPCs (`backend/migrations/0054_private_identity.sql:32-118`, `124-466`); the backend adapter invokes only those RPCs, normalizes hashes/subjects/emails, and encrypts staff profile fields with staff-id/field AAD (`backend/app/core/supabase_identity.py:124-137`, `166-180`, `193-289`).
- **Staff auth:** role comes only from the stored staff record, not JWT role/user claims, and disabled staff are rejected on every request (`backend/app/core/staff_auth.py:137-159`; development stand-in also checks disabled at `198-201`).
- **Production wiring:** production requires Supabase URL/key, `ENCRYPTION_KEY`, JWT verification configuration, and constructs `SupabaseRepository` + `SupabaseIdentityRepository`; it refuses in-memory storage (`backend/app/application.py:153-249`).
- **Audit chain:** writes use `append_audit_event` through `SupabaseAuditRepository` (`backend/app/core/supabase_audit.py:60-108`), but the live drift in §4.1 blocks runtime success until migration `0056` is applied.

## 7. Prompt finding status (checkpoint labels C1–H4)

The labels in this section are the prompt-supplied finding labels available in the checkpoint (C1 Enrollment anonymity, C2 Invitation binding, H1 Atomic accept, H2 Role source, H3 Audit guard + chain forks, H4 Offboarding). They differ from the label scheme in `docs/db-reconciliation.md:750-755`, where C1/C2/H1–H4 instead refer to report_workflow, audit mutability, private identity schema, invitation acceptance, enrollment anonymity, and report+workflow atomicity. Do not conflate the two tables.

Status legend: **Implemented/verified statically** means code + live catalog/schema match; **live runtime pending** means the new integration test exists but was skipped locally without live credentials. No claim of live runtime success is made for skipped tests.

| Finding | Evidence in code/migrations | Live test added (skipped locally) | Current status |
|---|---|---|---|
| **C1 Enrollment anonymity** | `consume_enrollment_grant` uses DB clock, nulls `employee_ref`, stores hour-truncated `consumed_at_bucket` (`backend/migrations/0054_private_identity.sql:421-467`); adapter returns scrubbed record (`backend/app/core/supabase_identity.py:314-330`); enrollment route returns token once (`backend/app/stub/hr.py:709-724`). On-chain timing remains documented follow-up (`docs/db-reconciliation.md:835-839`). | `test_c1_enrollment_grant_is_single_use_and_anonymized` (`backend/tests/integration/test_live_identity.py:54`) | Implementation + catalog verified; live runtime pending (skipped). On-chain timing not changed. |
| **C2 Invitation binding** | Private invitation schema with normalized email/UUID subject/revocation/expiry (`backend/migrations/0054_private_identity.sql:54-92`); atomic accept RPC checks hash/expiry/revocation/use/subject/email (`292-375`); adapter normalization + Auth-admin confirmed-email lookup (`backend/app/core/supabase_identity.py:193-289`); HR routes use verified JWT `sub` only (`backend/app/stub/hr.py:655-707`). | `test_c2_invitation_binds_subject_and_email`, `test_c2_revoked_and_expired_invitations_rejected` (`backend/tests/integration/test_live_identity.py:111,156`) | Implementation + catalog verified; live runtime pending (skipped). The positive confirmed Auth-user email lookup is not exercised because no Auth user is created; see §10. |
| **H1 Atomic accept** | `accept_staff_invitation` locks invitation `FOR UPDATE`, marks single use, does plain `INSERT` (never upsert), and rolls back on failure (`backend/migrations/0054_private_identity.sql:292-375`); adapter maps DB rejection reasons (`backend/app/core/supabase_identity.py:238-253`). | `test_h1_concurrent_invitation_acceptance_is_atomic` with two-client barrier (`backend/tests/integration/test_live_identity.py:186`) | Implementation + catalog verified; live concurrency execution pending (skipped). |
| **H2 Role source** | `resolve_staff` ignores JWT role/user metadata and rejects unknown/disabled staff (`backend/app/core/staff_auth.py:137-159`); production wires private identity repo (`backend/app/application.py:226-235`). | `test_h2_h4_role_is_from_db_and_disabled_staff_rejected` (`backend/tests/integration/test_live_identity.py:224`) | Implementation + catalog verified; live execution pending (skipped). Earlier focused unit tests covered claim ignorance. |
| **H3 Audit guard + chain forks** | Append-only triggers/indexes/privileges and serialized idempotent RPC (`backend/migrations/0053_supabase_reconciliation.sql:123-174`, `211-307`); backend calls RPC (`backend/app/core/supabase_audit.py:60-108`). **Live 0053 drift breaks the RPC (`§4.1`).** | `test_live_audit_append_idempotency_chain_fork_guard_and_anchor`, `test_live_audit_function_uses_existing_hashtextextended` (`backend/tests/integration/test_live_audit.py:39,137`), plus catalog trigger/ACL checks (`backend/tests/integration/test_live_security_catalog.py:32,93`) | **Blocked:** static live source shows `hashtexttextended` typo; runtime chain-fork/idempotency cannot pass until migration `0056` is approved/applied. Destructive UPDATE/DELETE/TRUNCATE audit tests were not run. |
| **H4 Offboarding** | `set_staff_disabled` RPC updates `disabled_at` (`backend/migrations/0054_private_identity.sql:183-195`); `resolve_staff` and dev stand-in return 403 `staff_disabled` for disabled records (`backend/app/core/staff_auth.py:153-155`, `198-201`); adapter maps active state (`backend/app/core/supabase_identity.py:182-190`). | `test_h2_h4_role_is_from_db_and_disabled_staff_rejected` (`backend/tests/integration/test_live_identity.py:224`) | Implementation + catalog verified; live runtime pending (skipped). No live disable/cleanup was performed. |

## 8. M1–M11 and Low/INFO status (repository issue register mapping)

### 8.1 M1–M11 from `docs/db-reconciliation.md:756-766`

As noted in §2, these are the repository register's labels/wording; the original prompt's exact M1–M11 wording was not recovered. All are migrations already present in the branch (not newly applied in this response).

| ID | Summary from repository register | Evidence citation | Status / caveat |
|---|---|---|---|
| M1 | Six FK-covering indexes added | `docs/db-reconciliation.md:756`; live catalog verified indexes | Resolved in applied `0053`; live metadata verified. |
| M2 | Over-broad table/default privileges tightened | `docs/db-reconciliation.md:757`; `backend/migrations/0053_supabase_reconciliation.sql:366-387`; live ACL inventory §5.2 | Resolved for `postgres`-owned objects; `supabase_admin` defaults residual. |
| M3 | Legacy `0040_chain.sql` conflict; only `zk_members`/`zk_nullifiers` applied | `docs/db-reconciliation.md:758`; `backend/migrations/0055_chain_persistence.sql:17-33`; live RLS/ACL verified | Resolved; `0040` must not be applied. |
| M4 | Duplicate `report_workflow` proposals marked superseded | `docs/db-reconciliation.md:759`; `backend/migrations/0053_supabase_reconciliation.sql:34-42` canonical definition | Resolved; history preserved, no edit to `0051`/`0052`. |
| M5 | `rls_auto_enable()` advisor concern accepted/documented | `docs/db-reconciliation.md:760`; live advisors §5.4 | Accepted residual; intentionally not changed. |
| M6 | DB role CHECK matches `STAFF_ROLES` | `docs/db-reconciliation.md:761`; `backend/migrations/0054_private_identity.sql:32-93`; `backend/app/repositories/identity.py:18-20` | Resolved; live catalog verified. |
| M7 | Hash/subject/email validation normalized | `docs/db-reconciliation.md:762`; `0054` CHECKs and `backend/app/core/supabase_identity.py:238-289` | Resolved/static verified; live test pending. |
| M8 | AES-GCM AAD binds record identity/field | `docs/db-reconciliation.md:763`; `backend/app/core/supabase_repo.py:148-159`; `backend/app/core/supabase_identity.py:124-137`, `166-180`, `193-228` | Resolved per existing focused unit tests; live encryption round-trip pending. |
| M9 | Minimize/restrict/encrypt PII | `docs/db-reconciliation.md:764`; live private schema ACLs §5.2; `backend/migrations/0054_private_identity.sql:468-494` | Resolved/static verified; live runtime pending. |
| M10 | Retention/anonymization proposal; no automatic deletion | `docs/db-reconciliation.md:765`; proposal at `docs/db-reconciliation.md:841-847` | Documented only; no destructive action implemented. |
| M11 | Nullability/payload checks added while tables empty | `docs/db-reconciliation.md:766`; live 0-row inventory §5.1 | Verified metadata-only; no payload present. |

### 8.2 Low / informational observations actually evidenced

The original "Low" list wording was not recovered. The following low/INFO items are evidenced and tracked rather than invented:

- `rls_enabled_no_policy` INFO count 13 — expected deny-by-default posture (live advisors, §5.4).
- `unused_index` INFO count 6 — informational performance advisor on effectively empty tables.
- `supabase_admin` broad default ACLs in `public` — platform-owned residual (`docs/db-reconciliation.md:823-833`).
- On-chain enrollment timing correlation remains a blockchain/relayer follow-up; DB side scrubs/coarsens data (`docs/db-reconciliation.md:835-839`).
- Live integration suite is configured to skip cleanly absent credentials; live runtime, migration `0056`, and destructive audit tests remain unexecuted blockers (§10–§11).

## 9. Live integration test suite added

Files added under `backend/tests/integration/` (all gated; no fake/mock inside live tests):

- `live_support.py` — shared configuration/gating (`56-63`), live config (`105-122`), marked-case helper (`129-154`), read-only direct connection (`158-173`), artifact recorder (`176-260`), DB/Storage inventory helpers (`263-305`), private/chain inventory (`308-342`), preflight gate (`345-412`) and live context factory (`415-428`).
- `conftest.py` — session `live` fixture: checks gate/skip reason, runs read-only preflight before yielding any live context (`backend/tests/integration/conftest.py:1-25`).
- `test_live_identity.py` — enrollment anonymity/single-use/expiry, invitation subject/email/revocation/expiry, concurrent atomic acceptance, DB-authoritative role + disabled offboarding.
- `test_live_persistence.py` — marked report+workflow atomic save/reload, atomic rollback probe, evidence/storage encryption round-trip, messages/challenges/invitations/correlations round-trip.
- `test_live_audit.py` — audit chain append/idempotency/fork rejection/anchor persistence and a read-only source regression check for the `hashtextextended` drift.
- `test_live_security_catalog.py` — read-only catalog assertions for RLS/zero policies/ACL matrix, 11 RPC security-definer + search_path + execute privileges, both audit triggers enabled, and private bucket metadata.

### 9.1 Gating and environment requirements

Live tests run only when `INCOGNITO_DB_TESTS=1` and all required variables are non-empty:

- `SUPABASE_URL`
- `SUPABASE_SECRET_KEY`
- `ENCRYPTION_KEY` (valid URL-safe base64 decoding to 32 bytes)
- `DATABASE_URL` (used only for read-only direct preflight/catalog checks of `incognito_private` and `zk_*`, which `service_role` deliberately cannot access; optional `SUPABASE_STORAGE_BUCKET` defaults to `incognito-evidence`)

If any condition is absent, every live test is skipped cleanly with an explicit reason naming only missing variable names (never values). See `backend/tests/integration/live_support.py:56-63`.

### 9.2 Mandatory pre-flight inventory gate

Before any live test yields a write-capable fixture, `preflight_live_state` (`backend/tests/integration/live_support.py:345-412`) runs completely read-only and fails the session (`PreflightError`) if any existing row/object lacks test identity:

- Reads all `public.reports` and requires every `public_reference` to match `ZZTEST-<run_id>-<suffix>`.
- Reads every linked canonical table (`report_workflow`, `evidence_items`, `committee_challenges`, `witness_invitations`, `investigation_messages`, `audit_events`, `incident_correlations`) and requires every row to reference a marked report (plus evidence storage paths under `reports/<report_id>/`).
- Recursively lists every object in the configured Storage bucket and requires every path under `reports/<marked_report_id>/` (`backend/tests/integration/live_support.py:276-305`).
- Connects to `DATABASE_URL` in a forced read-only transaction (`backend/tests/integration/live_support.py:158-173`) and checks all `incognito_private` rows (`staff_identities`, `staff_invitations`, `enrollment_grants`) carry `zztest-` markers (or `NULL employee_ref` only after a consumed grant), and that `zk_members`/`zk_nullifiers` are empty (they have no permissible test-marker format) (`backend/tests/integration/live_support.py:308-342`).
- Any violation stops the run before any committing test.

### 9.3 Artifacts and cleanup boundary

- Exact created identifiers (report public references/row UUIDs, storage bucket/path, table row IDs, staff/invitation/grant IDs, audit event IDs) are recorded in `backend/tests/integration/.test-artifacts-<run_id>.json`.
- That path and its temp counterpart are ignored in `.gitignore:28-29`; artifacts must never be committed.
- Tests never clean up or truncate automatically. Cleanup of exact artifact IDs requires separate explicit approval. No artifact file exists in this workspace because no live test ran.

## 10. Execution evidence in this workspace

| Check | Command | Result |
|---|---|---|
| Integration collection/skip | `cd backend && ../.venv/bin/python -m pytest -q tests/integration` | `12 skipped, 1 warning in 0.05s` |
| Full backend suite | `cd backend && ../.venv/bin/python -m pytest -q` | `223 passed, 23 skipped, 2 warnings in 3.66s` |
| OpenAPI contract | `cd backend && ../.venv/bin/python scripts/check_contract.py` | `OpenAPI contract matches FastAPI` |
| Syntax | `../.venv/bin/python -m py_compile tests/integration/*.py` | `COMPILED_OK` |
| Gate smoke check | direct call to `skip_reason()` with unset, partial, and all-required env vars | unset/partial return missing names only; all-set returns `None` (no live connection attempted) |
| Helper smoke check | artifact recorder + marked case helper in temp dir | passed (no live/env touched) |
| Whitespace diff check | `git diff --check` | clean before commit |
| Earlier Task A baseline | summary from prior work | backend `223 passed, 11 skipped`; web `tsc`/Vite build succeeded; contract passed |

**Not executed / explicitly unverified:**

- No live integration test was executed against Supabase (missing `INCOGNITO_DB_TESTS=1` plus live `SUPABASE_URL`, `SUPABASE_SECRET_KEY`, `ENCRYPTION_KEY`, `DATABASE_URL`). All live assertions are pending; none is claimed as passing live.
- No migration was applied in this response. Live `0053` remains as captured, including the `hashtexttextended` typo.
- Destructive audit guard tests (`UPDATE`/`DELETE`/`TRUNCATE` against `audit_events`) were not attempted; that requires explicit approval.
- No cleanup was performed or needed (no live rows were inserted by this response).
- Supabase Auth dashboard settings, real Auth users/confirmed emails, and live Storage upload/download were not changed or exercised; manual follow-ups remain as documented in `docs/db-reconciliation.md:823-833`.

## 11. Outstanding approvals and next steps

1. **Migration `0056` (pending explicit `"go"`):** A new migration (number `0056`, never editing `0053`) must replace `public.append_audit_event` with the repository version using `hashtextextended(p_report_id::text, 0)`, restore the same `service_role`-only execute grant, and include a post-condition assertion that the stored function definition no longer contains `hashtexttextended`. Full SQL is presented in the accompanying approval response; it has **not** been created or applied here.
2. **Live integration run (after environment is supplied and approval):** Set `INCOGNITO_DB_TESTS=1` and provide `SUPABASE_URL`, `SUPABASE_SECRET_KEY`, `ENCRYPTION_KEY`, `DATABASE_URL` (optional `SUPABASE_STORAGE_BUCKET`), rerun the integration suite after migration `0056`, and inspect the generated `.test-artifacts-<run_id>.json`.
3. **Cleanup approval gate:** After any live run, provide/confirm exact artifact IDs before any cleanup SQL. No cleanup has been prepared or executed.
4. **Destructive audit tests gate:** Any future `UPDATE`/`DELETE`/`TRUNCATE` guard test against `audit_events` requires explicit approval and exact marked IDs.
5. **Manual Supabase Auth/Storage follow-ups:** Complete the dashboard checklist from `docs/db-reconciliation.md:823-833` outside SQL; verify advisors remain free of new defects.
