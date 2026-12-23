# Secure Evidence Vault, Evidence Integrity and Security Validation

Phases 04 (Encrypted Evidence Vault), 06 (Evidence Integrity) and 07 (Security Validation) in the
INCOGNITO repository, updated by the Phase 04/06/07 security remediation sprint.

This document describes what is implemented, what was tested, what is only development/demo
behavior, and what remains open or blocked on other developers. Do not describe the system as
production-ready because tests pass.

## 1. Status summary (development, tested integration, production)

| Area | Status | Notes |
|---|---|---|
| Vault cryptography (format v2) | Implemented and tested | Python reference, Dart, and browser WebCrypto tests use real crypto. |
| Signed recipient-key registry | Implemented and tested | Ed25519 authority; authority private key stays outside server/repo; clients verify certificates. |
| Legacy plaintext routes | Disabled by default in production, tested | `410 legacy_plaintext_evidence_disabled`; explicit dev flag only. |
| Vault upload in production API (`app.main`) | **Not integrated; upload disabled** | `410 vault_integration_incomplete` until production backend consolidation. |
| Supabase vault persistence | Fixed and tested against fake Supabase | Not run against a live Supabase project. |
| Audit concurrency (Supabase path) | Guarded DB RPC + migration 0061 | Tested concurrently against fake Supabase, not a live multi-worker Postgres. |
| Offline blockchain status | Fixed and tested | No fake tx hashes, no per-event `verified`; reports `NOT_ANCHORED`. |
| Browser key lifecycle | Implemented and built | Clears keys and revokes Blob URLs on logout/persona switch/reset/pagehide. Not viewed in a real browser UI session. |
| Staff authentication contract | Contract defined; production fails closed | Real staff authentication is a different developer's project. |
| Live Polygon Amoy anchoring | Not verified | No relayer/RPC/deployment was used. |
| Live Supabase storage/RPC | Not verified | Bucket creation, policies and RPC need deployment in a real project. |

## 2. Remediated audit findings

| Finding | Remediation | Where |
|---|---|---|
| P0 Recipient public-key substitution | Signed Ed25519 recipient certificates from a separate authority; authority public key pinned/provisioned in clients; server verifies registry and rejects unsigned/invalid/expired/revoked records and invalid rotations; clients verify certificates and pin observed version/key id before encrypting. | `app/vault/key_registry.py`, `keys.py`, `service.py`, `mobile/lib/integration/evidence_vault.dart`, `web/src/services/vaultCrypto.ts` |
| P0 Legacy plaintext upload/retrieval bypass | `ALLOW_LEGACY_PLAINTEXT_EVIDENCE` (dev only; ignored/forced off in production). Legacy upload and `/file` retrieval return `410 legacy_plaintext_evidence_disabled`. Production vault upload in `app.main` returns `410 vault_integration_incomplete`. No vault-to-legacy fallback. | `app/stub/main.py`, `app/stub/api.py`, `app/stub/hr.py`, `app/api/reports.py` |
| P1 Supabase restart corruption | Explicit `evidence_id` stored in metadata; no derivation from `.ciphertext` filenames; envelope/version/object/case preserved; missing storage is `UNVERIFIED`; orphan metadata reported in `/health`; pending staged records hidden. | `app/core/supabase_repo.py`, `app/stub/store.py`, `migrations/0061_evidence_identity_and_audit_guard.sql` |
| P1 Envelope metadata untrusted | Format v2 authenticates key id, display name, case id, evidence id, object id, MIME, size and version in AES-GCM AAD. Clients require expected case/evidence context. Unsalted plaintext SHA-256 removed from v2 and replaced with DEK-HKDF keyed HMAC commitment. v1 remains read-only for old records. | `app/vault/envelope.py`, web/Dart clients |
| P1 Recipient authorization/revocation | Grants are case-scoped active recipients only; revoked members excluded; no unconditional supervisory inclusion; grant/revocation/key-registry lifecycle audited. | `app/vault/service.py`, `app/stub/api.py`, `app/stub/main.py` |
| P1 Audit write concurrency | Supabase path uses `append_audit_event_guarded` RPC (advisory lock, expected sequence/previous hash, unique constraints) with retry; verification reads persisted rows, never an in-memory mirror. | `app/core/supabase_audit.py`, `migrations/0061_evidence_identity_and_audit_guard.sql`, `tests/stub/fake_supabase.py` |
| P1 Persistence/audit/object-storage consistency | Explicit staged lifecycle (`pending` → stored → audited → committed); compensation removes object and metadata on failure; pending evidence hidden after restart; retries reuse evidence id safely. | `app/vault/service.py`, `app/stub/store.py`, `app/core/supabase_repo.py` |
| P1 Independent blockchain verification | Standalone verifier uses operator RPC/chain id (Amoy 80002)/registry address, checks receipt status, target, `Anchored` event parameters and checkpoint heads; rejects bundle-supplied authority; distinguishes failed anchors from unavailable RPC. | `app/tools/verify_audit.py`, `app/chain/verifier.py` |
| P1 Bundle validation | One-to-one evidence ↔ `evidence_sealed` event validation, rejects extra/missing/mismatched evidence, invalid signatures are `FAILED`, missing trust material is `UNVERIFIED`, local failures stay `FAILED` when blockchain is unavailable. | `app/tools/verify_audit.py`, `app/integrity/evidence.py` |
| P1 Offline transaction status | Offline mode uses empty tx hashes/0 block number; per-event status is `pending_anchor`; overall `NOT_ANCHORED`; HR/export/bundle cannot show offline events as verified | `app/stub/chain.py`, `app/chain/verifier.py`, `app/stub/hr.py` |
| P1 Browser key lifecycle / PDF rendering | Key material and decrypted Blob URLs cleared on persona switch, reset, logout/session end and page hide; URLs revoked on close/unmount; PDF no longer embedded unsandboxed; no "open in new tab" for decrypted blobs; missing WebCrypto fails with explicit error. | `web/src/services/api.ts`, `web/src/hooks/useAuth.tsx`, `web/src/components/complaints/EvidenceIntegrityPanel.tsx` |
| Flaky `test_failed_write_returns_503_and_changes_nothing` | Test ignores concurrent `chain_anchor` rows and compares only real audit events before/after the rejected write. | `backend/tests/stub/test_supabase_persistence.py` |

## 3. Authenticated recipient public-key distribution

- Authority: Ed25519 signing key generated outside the repo by `backend/scripts/vault_keys.py`.
  The server receives only the authority public key (`VAULT_REGISTRY_AUTHORITY_KEY_PATH` or
  `VAULT_REGISTRY_AUTHORITY_KEY_B64`). The authority private key is never loaded by the app.
- Registry file (`VAULT_KEYRING_PATH`): `{authority_key_id, records:[signed certificates], keys:{trusted audit keys}}`.
  Each certificate signs canonical JSON with sorted keys of
  `{v, authority_key_id, recipient_id, key_id, key_version, algorithm, public_key, status,
  not_before, not_after, issued_at, rotated_from}`. Signature is base64url Ed25519.
- Server verifies every record at startup (`sign_rotation_chain`); invalid signature, expired,
  revoked, duplicate version or invalid rotation makes keyring loading fail closed (`/health`
  reports `keyring_invalid`, recipient route returns 503).
- Active map: latest valid, non-revoked, in-window certificate per recipient. Historical records
  stay in the file to prove rotations. Grants are created only for recipients allowed by the case
  policy (`investigator + current committee`, no global supervisors).
- Clients:
  - Flutter/Dart: `EvidenceVault.verifyRecipients` verifies each certificate against the pinned
    authority key (`--dart-define=VAULT_REGISTRY_AUTHORITY_KEY=...` / optional `_KEY_ID`), rejects
    missing/invalid/expired/revoked/unknown-authority/response-field mismatch, and pins key id and
    version for the session: higher version must name the pinned previous key id in `rotated_from`.
  - Browser: `verifyRecipientCertificate` / `verifyRecipients` in `vaultCrypto.ts` verify Ed25519
    with WebCrypto where supported; browsers without Ed25519 fail closed with
    `registry_verification_unsupported`. Rotation pinning is implemented in the verifier.
    The current dashboard does not encrypt/upload evidence, so these functions are library + test
    coverage until a browser encryption flow is added.
  - X25519 key unwrap in browsers uses `@noble/curves` (audited implementation) because current
    Chromium/WebCrypto does not provide usable X25519. HKDF, AES-GCM and HMAC use WebCrypto and
    fail closed when WebCrypto is missing.
- Lifecycle audit: registration, rotation and revocation records are written to
  `VAULT_KEY_AUDIT_LOG_PATH` (JSON lines); claim/revocation operations also append audit events
  (`evidence_key_granted`, `evidence_key_revoked`).

## 4. Envelope format, versioning and migration

Format `incognito.evidence.vault`, version 2 (current):

- AES-256-GCM payload with fresh 256-bit DEK and 96-bit nonce. Tag is the last 16 bytes.
- Fields: `format, version, algorithm, object_id, case_id, evidence_id, mime, plaintext_size,
  plaintext_commitment, nonce, key_id, key_grants, ciphertext_sha256, ciphertext_length,
  display_name`.
- AAD v2:
  `incognito-vault-v2|AES-256-GCM|case={case}|evidence={evidence}|object={object}|mime={mime}|size={size}|key_id={key_id}|display_name={display}|commitment={commitment}`.
- Key wrap: per-recipient X25519 ephemeral ECDH → HKDF-SHA256 (`incognito-vault-v2:keywrap`, empty
  salt) → AES-256-GCM. Wrap AAD binds `recipient_id`, recipient `key_id`, `key_version`, ephemeral
  public key, case id and evidence id. Each grant carries `key_version`.
- Plaintext commitment: `HMAC-SHA256(HKDF-SHA256(DEK, info="incognito-vault-v2:plaintext-commit"), plaintext)`.
  No unsalted plaintext SHA-256 is exposed in v2 envelopes.
- Client-generated `evidence_id` (`EVD-<4..32 alphanum>`) is required, authenticated in both AADs,
  and used as the server record id. Clients must pass expected case id and evidence id from the
  request context before decryption; mismatch fails (`context_required`, `case_mismatch`,
  `evidence_mismatch`).
- Modification of top-level `key_id`, `display_name`, case/evidence/object id, MIME, size,
  commitment, recipient grant, key version, nonce, ciphertext or tag fails authentication.
- Version 1 is legacy read-only: it carries old AAD and `plaintext_sha256`. New uploads use v2.
  `ALLOW_LEGACY_ENVELOPE_V1` defaults false and is for development/migration only; it is disabled in
  production. Old v1 records remain readable with old AAD/key-wrap. Plan a re-upload/migration for
  old evidence before removing v1 decryption.

## 5. Recipient authorization, revocation and key rotation

- Grants are created only from the server-side case policy: assigned investigator + current
  non-revoked committee members that have active certificates. Supervisory users are not
  automatically included; they receive a grant only if explicitly authorized for that case.
- Retrieval re-checks case authorization at request time (revoked members get 403).
- Revocation of a recipient registry record prevents new grants and makes the server/client reject
  the key. Removing a committee member also records an `evidence_key_revoked` audit event.
- Limits (not claimed otherwise): revoking a registry entry or removing access prevents future
  access and new grants. It **does not destroy private keys already distributed** and does not
  re-wrap existing DEKs or re-encrypt existing evidence. Someone who kept an old private key and
  old ciphertext could still decrypt that copy. Re-encryption/re-grant and old-record retirement
  are future work. Forward secrecy for old ciphertext is not provided.

## 6. Supabase persistence and restart behavior

- `evidence_items.evidence_id` is stored explicitly (migration 0061 adds the column + unique index
  per report). Logical ids are never derived from `.ciphertext` paths.
- Persisted records keep evidence id, case association, storage object path, MIME, size, ciphertext
  fingerprint, vault version and envelope (via workflow/persistence state).
- On restart, `SupabaseRepository.load` rebuilds cases from DB rows and storage references. If a
  storage object is missing, verification returns `UNVERIFIED` (missing material), not `FAILED`
  tamper, and vault retrieval returns 503. Orphan metadata for an unknown report is detected and
  listed in `/health` `database.problems` instead of crashing.
- Migration 0061 is required before production use of explicit evidence ids/audit RPC.

### Staged persistence lifecycle

Vault upload is a documented staged workflow because object storage and Postgres do not share one
transaction:

1. Put ciphertext in private storage.
2. Insert evidence metadata row with `lifecycle=pending` and save report state with pending
   evidence.
3. Append `evidence_sealed` audit event.
4. Mark evidence committed and save report.

Compensation runs on failure before/during audit: metadata row and stored object are removed and
the pending report state is restored, so the API reports failure and the case shows no evidence.
On restart, pending evidence is not exposed (hidden, 404 for vault, listed as incomplete staged
evidence in `/health`). Retrying the same upload after clearing the fault reuses the same envelope
evidence id and succeeds with one metadata row and one object.

## 7. Audit concurrency and verification

- Persistent Supabase path uses migration `0061_evidence_identity_and_audit_guard.sql`:
  - unique `(report_id, evidence_id)` for evidence;
  - unique `(report_id, seq)` for audit events;
  - `append_audit_event_guarded(...)` RPC takes a per-report advisory transaction lock, checks the
    expected sequence and previous hash, then inserts the event in one transaction.
- `SupabaseAuditRepository.append` calls the RPC and retries on contested sequence. It has no
  authoritative in-memory mirror; `events()`/`anchors()` read persisted rows.
- Tests cover simultaneous append from multiple threads/repository instances (continuous sequence
  1..N and valid hash chain), duplicate seq detection, and forced forks.
- This was tested against the in-memory fake Supabase. A live multi-worker Postgres test was not
  run; migration 0061 and the RPC must be applied and load-tested in the real Supabase project.
- Database-level detection: gaps/duplicate seq, broken prev/entry hash, checkpoint head mismatch.
  Tail truncation with a signed checkpoint/anchor is `FAILED`; without any external checkpoint or
  anchor a truncated tail is indistinguishable from the original chain (`VERIFIED` local chain,
  overall `UNVERIFIED` because no checkpoint), which is a documented limitation.

## 8. Independent blockchain verification

`backend/app/tools/verify_audit.py` (CLI + library):

- Requires operator-supplied RPC URL, expected chain id (default 80002 for Polygon Amoy) and
  independently configured registry contract address. A registry address inside the bundle is
  rejected if it differs from the operator configuration.
- Checks connected RPC chain id; wrong network is `FAILED`.
- Requires transaction receipt `status == 1`, receipt `to` equal to the expected registry contract,
  a matching `Anchored(bytes32 caseKey, uint64 seq, bytes32 head, uint256)` log with matching case
  key, sequence and head, and matching checkpoint head.
- Missing receipt/event/parameters or failed transaction is `FAILED`; RPC connectivity/timeout is
  `UNVERIFIED` (`blockchain_verification_unavailable`); an unavailable blockchain never hides a
  known local integrity failure.
- Bundle validation requires one-to-one correspondence between evidence objects and
  `evidence_sealed` events (evidence id, case id, object id, MIME, size/hash binding), rejects
  extra unreferenced evidence, missing evidence and mismatched references.
- Checkpoint signature mismatch with trusted keys is `FAILED`; missing/unknown trust material is
  `UNVERIFIED`; bundle-supplied keys are treated as untrusted for trust decisions.
- Offline mode never fabricates tx hashes, block numbers or per-event `verified`. Overall status is
  `NOT_ANCHORED`; receipts have no explorer URL; HR audit rows show `pending_verification` and no tx
  hash; bundles have `external: false`.
- No live Amoy transaction or contract deployment was performed. Live verification must be run
  against independently configured operator RPC/registry/chain id before claiming live anchoring.

## 9. Browser and mobile security behavior

### Browser (`web/`)

- Private vault key is kept in memory only (session map by staff id). It is never written to
  storage, logged or included in errors.
- Persona switch, explicit reset, logout/session end and page hide clear all keys and revoke all
  tracked decrypted-evidence Blob URLs. Closing the evidence panel revokes that URL and removes it
  from tracking. Decryption results are zeroed after Blob creation; if the user switches during
  decryption, plaintext is discarded.
- Vault evidence is fetched only through the vault endpoint; no plaintext fallback. Decryption
  requires expected case id and evidence id and verifies the keyed commitment.
- Unavailable WebCrypto fails with an explicit error (`webcrypto_unavailable`); unsupported Ed25519
  verification fails with `registry_verification_unsupported`; there is no weaker silent fallback.
  X25519 uses `@noble/curves` because WebCrypto X25519 is not available in current Chromium (and
  Node); HKDF/AES-GCM/HMAC use WebCrypto.
- PDF iframe is sandboxed with no permissions (`sandbox=""`, `referrerPolicy="no-referrer"`), with a
  download fallback. "Open in new tab" for decrypted blobs was removed. Text iframes are sandboxed.
- Browser UI behavior (key clearing, URL revocation, PDF rendering) was not manually viewed in a
  real interactive browser session; it was type-checked/built and the crypto harness was run in
  headless Chrome. Manual UI verification is still required.

### Mobile (`mobile/`)

- Encryption uses format v2 with client-generated `evidence_id`, commitment, grant key versions and
  v2 AAD/wrap AAD.
- Recipient keys are verified against the pinned Ed25519 authority before encryption; session pins
  reject unauthenticated replacement or rollback.
- Decryption accepts v2 with required expected case/evidence context, and legacy v1 read-only.
- Legacy reporter plaintext upload path is still called only by explicit legacy code paths/tests;
  production backend rejects it.

### Cross-platform crypto tests

- `mobile/test/integration/evidence_vault_test.dart`: real Dart crypto; decrypts a Python-generated
  v2 vector and v1 vector, verifies Python-generated Ed25519 certificates and rejects substitution,
  expired/revoked certs, rogue rotation and rollback; context/metadata tamper tests.
- `backend/tests/security/test_cross_platform_vectors.py`: real Python crypto decrypts a real
  Dart-generated v2 vector from `shared/security_test_vectors.json`.
- `web/test/vault-vectors.test.mjs`: real WebCrypto (Node) verifies certificates, decrypts Python v2
  and v1 vectors, rejects tamper/context and tests missing-WebCrypto fail-closed.
- `web/test/browser-vault.html` + `browser-vault.ts`: real headless Chrome run of the WebCrypto
  vector/certificate harness. Result: 7/7 passed; Chrome reported `ed25519WebCrypto: true`,
  `x25519WebCrypto: false` (so the noble X25519 implementation is required in Chromium).
  Firefox/Safari were not run. Any browser without Ed25519 WebCrypto fails closed.

## 10. New and updated regression tests

`backend/tests/security/test_remediation_regressions.py` adds tests for:

- attacker key substitution rejected by client and server keyring; attacker key cannot decrypt;
  legitimate recipient can;
- invalid registry signature, expired/revoked certificates, authenticated rotation, invalid
  rotation/rollback, registry lifecycle audit log;
- production legacy upload/retrieval rejection (`410`), production API route guard, no plaintext
  vault fallback, HR/vault routes fail closed without verified staff auth;
- Supabase restart reconstruction (evidence id, envelope, fingerprint, decrypt), missing storage,
  orphan metadata, failed audit write compensation + clean retry, metadata failure cleanup, pending
  staged evidence hidden;
- concurrent guarded audit append (continuous sequence + valid chain), duplicate seq/fork detection;
- bundle extra/missing/mismatched evidence, invalid checkpoint signature classification,
  unavailable blockchain not hiding local failure, tail truncation with/without checkpoint, offline
  no fabricated tx/per-event verified status.

`backend/tests/security/test_blockchain_security.py` adds wrong chain id, failed tx, missing
`Anchored` event, wrong event parameters, forged bundle registry address, receipt RPC timeout.

`backend/tests/security/test_encryption_attacks.py`, `test_integration_workflow.py`, and existing
stub tests were updated for v2, signed certificates, case-scoped recipients, production/offline
semantics and the fixed flaky persistence test.

Existing stub/HR tests now expect offline events to be `pending_anchor`/`pending_verification` with
no tx hash, matching the audit requirement.

## 11. Commands to run checks

Backend security suite and full tests (from repo root, Git Bash):

```bash
cd backend
PYTHONDONTWRITEBYTECODE=1 python -m pytest -p no:cacheprovider -q tests/security
PYTHONDONTWRITEBYTECODE=1 python -m pytest -p no:cacheprovider -q tests
```

Mobile crypto tests and analyze:

```bash
cd mobile
/c/Users/Aahana/flutter/bin/flutter test test/integration/evidence_vault_test.dart
/c/Users/Aahana/flutter/bin/flutter analyze lib/integration/evidence_vault.dart lib/integration/live_repository.dart
```

Web typecheck/build and crypto vectors:

```bash
cd web
npm run build
node --experimental-transform-types test/vault-vectors.test.mjs
```

Browser WebCrypto harness (headless Chrome):

```bash
# build test/browser-vault.html with Vite into a temp dir, serve over 127.0.0.1, then:
chrome.exe --headless=new --disable-gpu --no-sandbox --virtual-time-budget=8000 \
  --dump-dom "http://127.0.0.1:<port>/test/browser-vault.html"
```

Development setup (keys outside repo):

```bash
cd backend
python scripts/vault_keys.py --out-dir ../.secrets --recipients usr_elena,usr_sarah,usr_marcus \
  --public-out ../.secrets/vault_public_keyring.json --audit-key-id audit-key-1
# Pin the printed authority public key in clients:
#   Flutter: --dart-define=VAULT_REGISTRY_AUTHORITY_KEY=<b64url raw or PEM>
#   Browser: pass the authority key to verifyRecipientCertificate/verifyRecipients
export VAULT_STORAGE_DIR="$(pwd)/.vault_dev"
export VAULT_KEYRING_PATH="$(pwd)/../.secrets/vault_public_keyring.json"
export VAULT_REGISTRY_AUTHORITY_KEY_PATH="$(pwd)/../.secrets/registry_authority_public_key.pem"
export VAULT_KEY_AUDIT_LOG_PATH="$(pwd)/../.secrets/vault_key_audit.jsonl"
export AUDIT_SIGNING_KEY_PATH="$(pwd)/../.secrets/audit_checkpoint_signing_key.pem"
export AUDIT_SIGNING_KEY_ID=audit-key-1
export AUDIT_TRUSTED_KEYS_PATH="$(pwd)/../.secrets/vault_public_keyring.json"
export CHAIN_MODE=offline STUB_ADMIN_KEY=adm
python -m uvicorn app.stub.main:app --host 127.0.0.1 --port 8010
```

## 12. Environment configuration

See root `.env.example` and `backend/.env.example` for placeholders. Never commit `.env`,
generated private keys or `.secrets/`.

| Variable | Purpose |
|---|---|
| `APP_ENV` | `development`/`test`/`integration`/`production`. Production forces legacy plaintext off, refuses offline mode and local vault storage, and requires verified staff auth. |
| `ENCRYPTION_KEY` | Stub state field encryption (URL-safe base64 32 bytes). Not the vault DEK. |
| `VAULT_STORAGE_PROVIDER` / `VAULT_STORAGE_DIR` | Supabase storage in production; explicit local dev dir outside repo only in development. |
| `VAULT_KEYRING_PATH` | Signed registry JSON (`authority_key_id`, `records`, `keys`). Unsigned old-format keyrings are rejected. |
| `VAULT_REGISTRY_AUTHORITY_KEY_PATH` / `_B64` | Public Ed25519 authority verification key. Required for signed registry loading. |
| `VAULT_KEY_AUDIT_LOG_PATH` | Optional JSON-lines audit log for key registration/rotation/revocation. |
| `ALLOW_LEGACY_PLAINTEXT_EVIDENCE` | Dev/migration only. Always disabled in production. Default true in dev for old tests; set false to harden dev. |
| `ALLOW_LEGACY_ENVELOPE_V1` | Dev/migration only; allows v1 uploads. Default false; production rejects v1 uploads. |
| `ALLOW_STUB_STAFF_AUTH` | Dev/integration stub header auth (`X-Stub-Admin`/`X-Staff-Id`). Disabled in production; production needs `app.state.auth_provider`. |
| `AUDIT_SIGNING_KEY_PATH` / `_B64`, `_ID`, `AUDIT_TRUSTED_KEYS_PATH` | Ed25519 checkpoint signing and trusted public keys. |
| `SUPABASE_URL`, `SUPABASE_SECRET_KEY` | Production Supabase repo/storage; migration 0061 required. |
| `CHAIN_MODE`, `AMOY_RPC_URL`, `REGISTRY_ADDRESS`, `SEMAPHORE_ADDRESS`, `SEMAPHORE_GROUP_ID`, `DATABASE_URL` | Blockchain config. Independent verifier needs operator RPC, registry address and chain id 80002. |
| `VAULT_REGISTRY_AUTHORITY_KEY` / `_KEY_ID` | Client pinning (Flutter `--dart-define`; browser library config). |

## 13. Dependencies owned by other developers / production blockers

1. **Staff authentication and verified principal contract** — `app/security/principal.py` defines
   `AuthProvider.verify(request)` returning `{id, name, role}`. Production requires
   `app.state.auth_provider`; otherwise HR/vault routes fail closed with
   `503 staff_auth_not_configured`. `X-Staff-Id`/`X-Stub-Admin` are not production auth. The real
   provider must be implemented by the staff authentication developer and wired into
   `app.state.auth_provider`.
2. **Production backend consolidation** — `app.main` does not implement vault routes. Evidence
   upload there is disabled (`410 vault_integration_incomplete`) until the production developer
   integrates `app/vault` and `app/integrity` with the production auth and persistence layers.
3. **Live Supabase deployment** — apply migration `0061_evidence_identity_and_audit_guard.sql`,
   create private storage bucket/policies, verify RPC and multi-worker behavior, and test against
   the real project. Not done here (no live infrastructure changes allowed).
4. **Production KMS/HSM and key provisioning** — authority signing key and recipient private keys
   need an approved keystore/issuance process. Development helper scripts are not production key
   management.
5. **Live Polygon Amoy anchoring/verification** — not run; no funded relayer/RPC or contract
   deployment was used. Operator must independently configure chain id 80002 and registry address.
6. **Legacy evidence migration** — old plaintext evidence and v1 encrypted evidence remain readable
   where configured; migration/retirement plan needed before removing legacy routes/decryptors.

## 14. Remaining production risks and limitations

- Passing tests does not make the platform production-ready. The items above are real blockers.
- Revocation does not erase previously distributed private keys or old ciphertext; no re-encryption
  or DEK re-wrap exists. Forward secrecy is not provided.
- Audit tail truncation without any external checkpoint/anchor is undetectable by the chain alone;
  use frequently published checkpoints and live anchoring. Old audit signing keys must be protected.
- Advisory locks/RPC were tested with an in-memory fake only; real Postgres multi-worker behavior
  must be load-tested after migration.
- Live event verification depends on RPC/receipt availability and correct operator configuration;
  reorg/finality beyond receipt checks is not handled.
- Browser/WebCrypto support varies. Chromium lacks WebCrypto X25519, so browser decryption uses
  `@noble/curves`; browsers without Ed25519 WebCrypto fail closed for certificate verification.
  Real-browser UI verification (key clearing, Blob revocation, PDF sandbox) still needs manual QA.
- Metadata leakage remains: case id, MIME, size, sanitized display name, ciphertext length and
  timestamps are visible to the server.
- Legacy dev plaintext routes still exist in non-production when enabled; production disables them.
  Tests and old code paths that use them are not production-safe.
- Checkpoints in the stub persist only with state/Supabase persistence; no KMS/HSM, no automatic
  key recovery, no proxy re-encryption, no malware scanning of evidence content.
- Evidence authenticity/truthfulness, reporter device compromise and endpoint compromise remain
  outside cryptographic integrity guarantees.
- Independent security review/penetration test is still required.
