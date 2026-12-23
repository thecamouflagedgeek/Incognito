"""Remediation regression tests for audit findings (P0/P1)."""
from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.chain.audit_log import AuditLog
from app.chain.hashing import case_key, commitment, entry_hash, ZERO_HASH
from app.chain.checkpoints import load_trusted_keys
from app.core.supabase_audit import SupabaseAuditRepository
from app.core.supabase_repo import SupabaseRepository, report_row_id
from app.stub.main import create_app
from app.stub.store import Case, Evidence, token_hash
from app.tools.verify_audit import verify_bundle
from app.vault.envelope import EnvelopeError, decrypt_evidence, encrypt_evidence
from app.vault.key_registry import (RegistryError, load_authority_public_key, make_certificate,
                                    sign_rotation_chain, verify_certificate)
from app.vault.keys import RecipientKeyring, generate_recipient_keypair
from tests.security.conftest import (AUTHORITY_KEY_ID, STAFF_ELENA, STAFF_MARCUS, STAFF_PRIYA,
                                     STAFF_SARAH, KeyMaterial, auth, encrypt_for_case, make_env,
                                     recipient_keys, submit, upload_vault, verify_recipients)
from tests.stub.fake_supabase import FakeSupabase


# ---- P0: authenticated recipient key registry ----------------------------------------------------

def test_attacker_key_substitution_rejected_and_not_encrypted_to(client, keys):
    case_id, token = submit(client)
    body = client.get(f"/reports/{case_id}/vault-recipient-keys", headers=auth(token)).json()
    attacker_priv, attacker_pub = generate_recipient_keypair()
    authority = load_authority_public_key(keys.authority_public_pem)

    # Exact audit attack: swap the public key in the server response/keyring but keep the signature.
    tampered = copy.deepcopy(body["recipients"])
    elena = next(x for x in tampered if x["recipient_id"] == "usr_elena")
    elena["public_key"] = attacker_pub
    elena["certificate"]["public_key"] = attacker_pub
    with pytest.raises(RegistryError) as exc:
        verify_certificate(elena["certificate"], authority,
                           expected_authority_key_id=AUTHORITY_KEY_ID)
    assert exc.value.code == "invalid_signature"

    # Attacker re-signs with their own authority key: pinned authority rejects it.
    fake_authority = __import__("cryptography.hazmat.primitives.asymmetric.ed25519",
                                fromlist=["Ed25519PrivateKey"]).Ed25519PrivateKey.generate()
    forged = make_certificate(authority=fake_authority, authority_key_id=AUTHORITY_KEY_ID,
                              recipient_id="usr_elena", key_id="recipient-usr_elena-1",
                              public_key_b64=attacker_pub, not_before=keys.not_before,
                              not_after=keys.not_after)
    with pytest.raises(RegistryError) as exc2:
        verify_certificate(forged, authority, expected_authority_key_id=AUTHORITY_KEY_ID)
    assert exc2.value.code in ("authority_mismatch", "invalid_signature")

    # Verified recipients only: encrypting to the verified key protects the real recipient.
    verified = verify_recipients(body["recipients"], {AUTHORITY_KEY_ID: keys.authority_public_pem})
    elena_tuple = next((rid, kid, pub, ver) for rid, kid, pub, ver, _ in verified
                       if rid == "usr_elena")
    envelope, ct = encrypt_evidence(b"substitution attack evidence", case_id=case_id,
                                    mime="text/plain", recipients=[elena_tuple])
    with pytest.raises(EnvelopeError) as exc3:
        decrypt_evidence(envelope, ct, private_key_b64=attacker_priv, recipient_id="usr_elena",
                         expected_case_id=case_id, expected_evidence_id=envelope["evidence_id"])
    assert exc3.value.code == "key_unwrap_failed"
    assert decrypt_evidence(envelope, ct, private_key_b64=keys.private["usr_elena"],
                            recipient_id="usr_elena", expected_case_id=case_id,
                            expected_evidence_id=envelope["evidence_id"]) == b"substitution attack evidence"


def test_attacker_key_substitution_rejected_by_server_keyring(tmp_path, keys):
    attacker_priv, attacker_pub = generate_recipient_keypair()
    tampered_records = copy.deepcopy(keys.records)
    for rec in tampered_records:
        if rec["recipient_id"] == "usr_elena":
            rec["public_key"] = attacker_pub  # signature no longer matches
    keys.write_registry(tampered_records)
    app = create_app(make_env(tmp_path, keys))
    with TestClient(app) as c:
        health = c.get("/health").json()
        assert "keyring_invalid" in (health["vault"].get("error") or "")
        assert health["vault"]["recipient_keys"] == 0
        case_id, token = submit(c)
        r = c.get(f"/reports/{case_id}/vault-recipient-keys", headers=auth(token))
        assert r.status_code == 503 and attacker_pub not in r.text


def test_invalid_registry_signature_rejected(tmp_path, keys):
    bad = copy.deepcopy(keys.records)
    bad[0]["signature"] = bad[0]["signature"][:-4] + "AAAA"
    keys.write_registry(bad)
    app = create_app(make_env(tmp_path, keys))
    with TestClient(app) as c:
        h = c.get("/health").json()
        assert "keyring_invalid" in (h["vault"].get("error") or "")
        assert h["vault"]["recipient_keys"] == 0


def test_expired_and_revoked_certificates_rejected(keys):
    authority = load_authority_public_key(keys.authority_public_pem)
    expired = keys.sign("usr_elena", "recipient-usr_elena-2", keys.public["usr_elena"],
                        not_before="2020-01-01T00:00:00+00:00", not_after="2020-01-02T00:00:00+00:00")
    with pytest.raises(RegistryError) as exc:
        verify_certificate(expired, authority, expected_authority_key_id=AUTHORITY_KEY_ID)
    assert exc.value.code == "certificate_expired"
    revoked = keys.sign("usr_elena", "recipient-usr_elena-2", keys.public["usr_elena"],
                        status="revoked")
    with pytest.raises(RegistryError) as exc2:
        verify_certificate(revoked, authority, expected_authority_key_id=AUTHORITY_KEY_ID)
    assert exc2.value.code == "certificate_revoked"
    # Server registry: expired/revoked latest record is not offered for new grants.
    records = [r for r in keys.records if r["recipient_id"] != "usr_elena"] + [expired]
    keys.write_registry(records)
    app = create_app(make_env(keys.tmp, keys))
    with TestClient(app) as c:
        case_id, token = submit(c)
        offered = c.get(f"/reports/{case_id}/vault-recipient-keys", headers=auth(token)).json()
        assert "usr_elena" not in {k["recipient_id"] for k in offered["recipients"]}


def test_authenticated_key_rotation_supported_and_unauthorised_replacement_rejected(tmp_path, keys):
    new_priv, new_pub = generate_recipient_keypair()
    new_rec = keys.sign("usr_elena", "recipient-usr_elena-2", new_pub, key_version=2,
                        rotated_from="recipient-usr_elena-1")
    # The signed registry keeps the history so an operator can verify the rotation chain.
    records = list(keys.records) + [new_rec]
    keys.write_registry(records)
    app = create_app(make_env(tmp_path, keys))
    with TestClient(app) as c2:
        case_id, token = submit(c2)
        offered = c2.get(f"/reports/{case_id}/vault-recipient-keys", headers=auth(token)).json()
        elena = next(k for k in offered["recipients"] if k["recipient_id"] == "usr_elena")
        assert elena["key_id"] == "recipient-usr_elena-2" and elena["key_version"] == 2
        assert elena["public_key"] == new_pub
        env, ct = encrypt_evidence(b"rotated key evidence", case_id=case_id, mime="text/plain",
                                   recipients=[("usr_elena", "recipient-usr_elena-2", new_pub, 2)])
        r = c2.post(f"/reports/{case_id}/evidence/vault", headers=auth(token),
                    data={"envelope": json.dumps(env)},
                    files={"file": ("c.bin", ct, "application/octet-stream")})
        assert r.status_code == 201, r.text
        ev_id = r.json()["evidence_id"]
        got = c2.get(f"/hr/cases/{case_id}/evidence/{ev_id}/vault", headers=STAFF_ELENA).json()
        assert decrypt_evidence(got["envelope"], base64.b64decode(got["ciphertext_b64"]),
                                private_key_b64=new_priv, recipient_id="usr_elena",
                                expected_case_id=case_id,
                                expected_evidence_id=ev_id) == b"rotated key evidence"
        with pytest.raises(EnvelopeError) as exc:
            decrypt_evidence(got["envelope"], base64.b64decode(got["ciphertext_b64"]),
                             private_key_b64=keys.private["usr_elena"], recipient_id="usr_elena",
                             expected_case_id=case_id, expected_evidence_id=ev_id)
        assert exc.value.code == "key_unwrap_failed"
    # An unauthenticated replacement (version bump without the correct previous key id) is rejected.
    authority = load_authority_public_key(keys.authority_public_pem)
    bad_rot = keys.sign("usr_elena", "recipient-usr_elena-3", new_pub, key_version=3,
                        rotated_from="recipient-someone-else-1")
    with pytest.raises(RegistryError) as exc2:
        sign_rotation_chain([*keys.records, bad_rot], authority)
    assert exc2.value.code == "unauthenticated_key_replacement"
    # A higher key version claiming an attacker key but pointing at a stale previous key is rejected.
    attack_priv, attack_pub = generate_recipient_keypair()
    attack_rot = keys.sign("usr_elena", "recipient-usr_elena-3", attack_pub, key_version=3,
                           rotated_from="recipient-usr_elena-1")
    with pytest.raises(RegistryError) as exc3:
        sign_rotation_chain([*keys.records, attack_rot], authority)
    assert exc3.value.code == "unauthenticated_key_replacement"
    assert attack_priv


def test_key_registry_lifecycle_audited(tmp_path, keys):
    client_app = create_app(make_env(tmp_path, keys))
    with TestClient(client_app):
        pass
    lines = [json.loads(x) for x in keys.key_audit_log.read_text(encoding="utf-8").splitlines() if x]
    assert any(e["action"] == "register" and e["recipient_id"] == "usr_elena" for e in lines)
    # Rotation and revocation records are audited on the next startup.
    new_priv, new_pub = generate_recipient_keypair()
    rot = keys.sign("usr_elena", "recipient-usr_elena-2", new_pub, key_version=2,
                    rotated_from="recipient-usr_elena-1")
    rev = keys.sign("usr_sarah", "recipient-usr_sarah-2", keys.public["usr_sarah"], key_version=2,
                    rotated_from="recipient-usr_sarah-1", status="revoked")
    records = list(keys.records) + [rot, rev]
    keys.write_registry(records)
    with TestClient(create_app(make_env(tmp_path, keys))):
        pass
    lines = [json.loads(x) for x in keys.key_audit_log.read_text(encoding="utf-8").splitlines() if x]
    assert any(e["action"] == "rotate" and e["recipient_id"] == "usr_elena" for e in lines)
    assert any(e["action"] == "revoke" and e["recipient_id"] == "usr_sarah" for e in lines)


# ---- P0: legacy plaintext bypass disabled in production ------------------------------------------

class _Provider:
    def verify(self, request):
        return {"id": "usr_elena", "name": "Elena Rostova", "role": "assigned_investigator"}


def _production_app(tmp_path, keys):
    env = make_env(
        tmp_path, keys, APP_ENV="production", CHAIN_MODE="live",
        AMOY_RPC_URL="http://127.0.0.1:1", RELAYER_PRIVATE_KEY="0x" + "0" * 63 + "1",
        SEMAPHORE_GROUP_ID="1", REGISTRY_ADDRESS="0x" + "11" * 20,
        SEMAPHORE_ADDRESS="0x" + "22" * 20, DATABASE_URL="postgresql://invalid:invalid@127.0.0.1:1/x",
        SUPABASE_URL="https://example.supabase.co", SUPABASE_SECRET_KEY="test-placeholder",
        SUPABASE_JWT_SECRET="test-only-production-jwt-secret-32-bytes-minimum",
        STAFF_JWT_ISSUER="https://example.supabase.co/auth/v1",
        ANCHOR_INTERVAL_S="3600", ALLOW_LEGACY_PLAINTEXT_EVIDENCE="true")
    return create_app(env, supabase_client=FakeSupabase())


def test_production_rejects_legacy_plaintext_upload_and_retrieval(tmp_path, keys):
    app = _production_app(tmp_path, keys)
    store = app.state.store
    token = "reporter-token-for-production-test"
    case = Case("INC-PROD-1", token_hash(token), json.dumps({
        "category": "Bullying", "title": "Prod case", "description": "Synthetic production case",
        "incident_date": "2026-10-09", "client_nonce": "nonce-prod-0001"}), "submitted",
        "2026-10-09T00:00:00Z")
    legacy_marker = b"LEGACY-PLAINTEXT-SECRET"
    case.evidence.append(Evidence("EVD-LEGACY01", "legacy.txt", "text/plain", len(legacy_marker),
                                  hashlib.sha256(legacy_marker).hexdigest(),
                                  base64.b64encode(legacy_marker).decode()))
    store.cases[case.case_id] = case
    c = TestClient(app)  # lifecycle not started: routes below fail closed before chain use
    # Explicit legacy flag cannot re-enable plaintext in production.
    assert app.state.legacy_plaintext_evidence is False
    r = c.post(f"/reports/{case.case_id}/evidence", headers=auth(token),
               files={"file": ("n.txt", b"plaintext", "text/plain")})
    assert r.status_code == 410 and r.json()["detail"]["reason"] == "legacy_plaintext_evidence_disabled"
    r2 = c.get(f"/reports/{case.case_id}/evidence/EVD-LEGACY01", headers=auth(token))
    assert r2.status_code == 410 and "LEGACY-PLAINTEXT-SECRET" not in r2.text
    assert base64.b64encode(legacy_marker).decode() not in r2.text
    # No verified staff auth dependency yet: secure HR/vault routes fail closed (not demo identity).
    r3 = c.get(f"/hr/cases/{case.case_id}/evidence/EVD-LEGACY01/file", headers=STAFF_ELENA)
    assert r3.status_code == 401 and r3.json()["detail"]["reason"] == "staff_auth_required"
    r4 = c.get(f"/hr/cases/{case.case_id}/evidence/EVD-LEGACY01/vault", headers=STAFF_ELENA)
    assert r4.status_code == 401
    # With a verified auth provider installed, legacy retrieval is still rejected in production.
    app.state.auth_provider = _Provider()
    r5 = c.get(f"/hr/cases/{case.case_id}/evidence/EVD-LEGACY01/file", headers={})
    assert r5.status_code == 410 and "LEGACY-PLAINTEXT-SECRET" not in r5.text
    assert base64.b64encode(legacy_marker).decode() not in r5.text


def test_production_api_upload_route_disabled(monkeypatch):
    import app.api.reports as prod_reports

    class Settings:
        app_env = "production"
        max_upload_bytes = 1024

    monkeypatch.setattr(prod_reports, "get_settings", lambda: Settings())
    with pytest.raises(HTTPException) as exc:
        asyncio.run(prod_reports.upload_evidence("INC-1", None, {"sub": "u1", "user_role": "investigator"}))
    assert exc.value.status_code == 410
    assert exc.value.detail["code"] == "vault_integration_incomplete"


def test_vault_upload_fails_closed_without_plaintext_fallback(client, monkeypatch):
    case_id, token = submit(client)
    from app.vault.storage import VaultStorageError
    vault = client.app.state.vault
    monkeypatch.setattr(vault.storage, "put", lambda *a, **k: (_ for _ in ()).throw(
        VaultStorageError("simulated unavailable")))
    envelope, ciphertext = encrypt_for_case(client, case_id, token, b"no fallback")
    r = client.post(f"/reports/{case_id}/evidence/vault", headers=auth(token),
                    data={"envelope": json.dumps(envelope)},
                    files={"file": ("c.bin", ciphertext, "application/octet-stream")})
    assert r.status_code == 503
    assert client.get(f"/reports/{case_id}", headers=auth(token)).json()["evidence"] == []


# ---- P1: Supabase vault persistence and staged lifecycle -----------------------------------------

@pytest.fixture
def supabase_env(tmp_path, keys):
    env = make_env(tmp_path, keys, ANCHOR_INTERVAL_S="3600")
    return env, FakeSupabase()


def _supabase_client(env, db):
    return TestClient(create_app(dict(env), supabase_client=db))


def test_supabase_vault_evidence_survives_restart(supabase_env, keys):
    env, db = supabase_env
    with _supabase_client(env, db) as c:
        case_id, token = submit(c)
        plaintext = b"supabase vault restart evidence"
        info, envelope, ciphertext = upload_vault(c, case_id, token, plaintext=plaintext)
        ev_id = info["evidence_id"]
        assert env  # row stores explicit evidence_id
        row = db.rows["evidence_items"][0]
        assert row["evidence_id"] == ev_id
        stored = db.objects[("incognito-evidence", row["storage_object_path"])]
        assert stored == ciphertext
        assert envelope["version"] == 2 and "plaintext_sha256" not in envelope
        # Destroy in-memory state by closing the app; rebuild from persisted rows only.
    with _supabase_client(env, db) as c2:
        view = c2.get(f"/reports/{case_id}", headers=auth(token))
        assert view.status_code == 200
        evs = view.json()["evidence"]
        assert len(evs) == 1
        assert evs[0]["evidence_id"] == ev_id and evs[0]["encrypted"] is True
        assert evs[0]["vault_version"] == 2
        got = c2.get(f"/hr/cases/{case_id}/evidence/{ev_id}/vault", headers=STAFF_ELENA)
        assert got.status_code == 200, got.text
        payload = got.json()
        assert payload["envelope"] == envelope
        ct = base64.b64decode(payload["ciphertext_b64"])
        assert hashlib.sha256(ct).hexdigest() == envelope["ciphertext_sha256"]
        assert decrypt_evidence(payload["envelope"], ct, private_key_b64=keys.private["usr_elena"],
                                recipient_id="usr_elena", expected_case_id=case_id,
                                expected_evidence_id=ev_id) == plaintext
        verify = c2.get(f"/hr/cases/{case_id}/evidence/{ev_id}/verify", headers=STAFF_ELENA).json()
        assert verify["verified"] is True and verify["sha256Matches"] is True
        assert verify["encrypted"] is True and verify["verificationStatus"] == "NOT_ANCHORED"


def test_supabase_missing_storage_object_and_orphaned_metadata(supabase_env, keys):
    env, db = supabase_env
    with _supabase_client(env, db) as c:
        case_id, token = submit(c)
        info, _, _ = upload_vault(c, case_id, token)
        ev_id = info["evidence_id"]
        row = db.rows["evidence_items"][0]
        del db.objects[("incognito-evidence", row["storage_object_path"])]
        verify = c.get(f"/hr/cases/{case_id}/evidence/{ev_id}/verify", headers=STAFF_ELENA).json()
        assert verify["verified"] is False
        assert verify["checks"]["storage_available"]["ok"] is False
        assert verify["verificationStatus"] == "UNVERIFIED"  # missing material, not proven tamper
        got = c.get(f"/hr/cases/{case_id}/evidence/{ev_id}/vault", headers=STAFF_ELENA)
        assert got.status_code == 503
        # Orphan metadata for an unknown report is detected and reported, never crashes loading.
        from app.core.supabase_repo import row_id
        db.rows["evidence_items"].append({
            "id": row_id("evidence", "EVD-ORPHAN01"), "report_id": row_id("report", "INC-NOPE"),
            "evidence_id": "EVD-ORPHAN01", "storage_object_path": "vault/x/EVD-ORPHAN01.ciphertext",
            "sha256_hex": "0" * 64, "mime_type": "text/plain", "size_bytes": 1,
            "created_at": "2026-10-11T00:00:00+00:00"})
    with _supabase_client(env, db) as c2:
        health = c2.get("/health").json()["database"]
        assert any("orphaned metadata" in p for p in health["problems"])


def test_supabase_failed_audit_write_compensates_and_allows_clean_retry(supabase_env, keys):
    env, db = supabase_env
    with _supabase_client(env, db) as c:
        case_id, token = submit(c)
        envelope, ciphertext = encrypt_for_case(c, case_id, token, b"staged evidence")
        db.fail_on.add("audit_events")
        r = c.post(f"/reports/{case_id}/evidence/vault", headers=auth(token),
                   data={"envelope": json.dumps(envelope)},
                   files={"file": ("c.bin", ciphertext, "application/octet-stream")})
        assert r.status_code == 503, r.text
        assert c.get(f"/reports/{case_id}", headers=auth(token)).json()["evidence"] == []
        assert db.rows["evidence_items"] == []
        assert db.objects == {}
        db.fail_on.clear()
        r2 = c.post(f"/reports/{case_id}/evidence/vault", headers=auth(token),
                    data={"envelope": json.dumps(envelope)},
                    files={"file": ("c.bin", ciphertext, "application/octet-stream")})
        assert r2.status_code == 201 and r2.json()["evidence_id"] == envelope["evidence_id"]
        assert len(db.rows["evidence_items"]) == 1 and len(db.objects) == 1


def test_supabase_metadata_failure_cleans_object(supabase_env, keys):
    env, db = supabase_env
    with _supabase_client(env, db) as c:
        case_id, token = submit(c)
        envelope, ciphertext = encrypt_for_case(c, case_id, token, b"staged evidence 2")
        db.fail_on.add("evidence_items")
        r = c.post(f"/reports/{case_id}/evidence/vault", headers=auth(token),
                   data={"envelope": json.dumps(envelope)},
                   files={"file": ("c.bin", ciphertext, "application/octet-stream")})
        assert r.status_code == 503
        assert db.objects == {} and db.rows["evidence_items"] == []
        assert c.get(f"/reports/{case_id}", headers=auth(token)).json()["evidence"] == []


def test_supabase_pending_staged_evidence_is_not_exposed(supabase_env, keys):
    env, db = supabase_env
    with _supabase_client(env, db) as c:
        case_id, token = submit(c)
        info, _, _ = upload_vault(c, case_id, token)
        case = c.app.state.store.cases[case_id]
        case.evidence[0].lifecycle = "pending"
        c.app.state.supabase.save_report(case)
    with _supabase_client(env, db) as c2:
        view = c2.get(f"/reports/{case_id}", headers=auth(token)).json()
        assert view["evidence"] == []
        got = c2.get(f"/hr/cases/{case_id}/evidence/{info['evidence_id']}/vault", headers=STAFF_ELENA)
        assert got.status_code == 404
        health = c2.get("/health").json()["database"]
        assert any("incomplete staged evidence" in p for p in health["problems"])


# ---- P1: audit concurrency and persisted verification --------------------------------------------

def _seed_report(db, case_id):
    rid = report_row_id(case_id)
    db.table("reports").insert({
        "id": rid, "public_reference": case_id, "category": "Other",
        "summary_ciphertext": "x", "description_ciphertext": "x", "severity": "medium",
        "status": "submitted", "created_at": "2026-10-11T00:00:00+00:00",
    }).execute()
    return rid


def test_supabase_audit_concurrent_append_is_continuous_and_chained():
    db = FakeSupabase()
    case_id = "INC-CONCURRENT"
    _seed_report(db, case_id)
    repo = SupabaseRepository(db, b"0" * 32)
    audit_repo = SupabaseAuditRepository(repo, {report_row_id(case_id): case_id})
    log = AuditLog(audit_repo)

    def write(i):
        return log.record(case_id, "inbox_message", {"message_id": f"MSG-{i}", "direction": "in"})

    with ThreadPoolExecutor(max_workers=8) as pool:
        events = list(pool.map(write, range(24)))
    persisted = audit_repo.events(case_id)
    assert len(persisted) == 24
    assert [e.seq for e in persisted] == list(range(1, 25))
    key = case_key(case_id)
    prev = ZERO_HASH
    for ev in persisted:
        c = commitment(ev.salt, ev.payload)
        assert c == ev.commitment
        head = entry_hash(key, prev, ev.seq, c)
        assert ev.prev_hash == prev and ev.entry_hash == head
        prev = head
    assert events and len({e.entry_hash for e in events}) == 24


def test_supabase_audit_duplicate_sequence_and_fork_detected():
    db = FakeSupabase()
    case_id = "INC-FORK"
    _seed_report(db, case_id)
    repo = SupabaseRepository(db, b"0" * 32)
    audit_repo = SupabaseAuditRepository(repo, {report_row_id(case_id): case_id})
    log = AuditLog(audit_repo)
    for i in range(3):
        log.record(case_id, "inbox_message", {"message_id": f"M-{i}", "direction": "in"})
    # Duplicate seq injection at the DB layer: unique index/RPC prevents new duplicates; simulate
    # a compromised row then verify events() surfaces it (not hidden by an in-memory mirror).
    rows = [r for r in db.rows["audit_events"] if r["report_id"] == report_row_id(case_id)]
    forged = copy.deepcopy(rows[1])
    forged["id"] = 999
    forged["event_hash"] = "0x" + "ab" * 32
    db.rows["audit_events"].append(forged)
    events = audit_repo.events(case_id)
    assert [e.seq for e in events] == [1, 2, 2, 3]
    key = case_key(case_id)
    prev = ZERO_HASH
    broken = False
    for expected, ev in enumerate(events, start=1):
        c = commitment(ev.salt, ev.payload)
        if ev.seq != expected or ev.prev_hash != prev or entry_hash(key, prev, ev.seq, c) != ev.entry_hash:
            broken = True
            break
        prev = ev.entry_hash
    assert broken


# ---- P1: bundle validation, checkpoint classification, offline semantics -------------------------

def _bundle_case(client):
    case_id, token = submit(client)
    upload_vault(client, case_id, token)
    cp = client.post(f"/hr/cases/{case_id}/checkpoint", headers=STAFF_SARAH)
    assert cp.status_code == 201, cp.text
    bundle = client.get(f"/hr/cases/{case_id}/verification-bundle", headers=STAFF_ELENA).json()
    return case_id, token, bundle


def test_bundle_rejects_extra_unreferenced_evidence(client, keys):
    _, _, bundle = _bundle_case(client)
    extra = copy.deepcopy(bundle["evidence"][0])
    extra["evidence_id"] = "EVD-EXTRA001"
    if isinstance(extra.get("envelope"), dict):
        extra["envelope"]["evidence_id"] = "EVD-EXTRA001"
    bundle["evidence"].append(extra)
    report = verify_bundle(bundle, trusted_keys=load_trusted_keys(keys.keyring_path),
                           trusted_source="provided")
    assert report["status"] == "FAILED"
    assert any("no evidence_sealed audit event" in e for e in report["audit_chain"]["errors"])


def test_bundle_rejects_missing_and_mismatched_evidence(client, keys):
    _, _, bundle = _bundle_case(client)
    missing = copy.deepcopy(bundle)
    missing["evidence"] = []
    report = verify_bundle(missing, trusted_keys=load_trusted_keys(keys.keyring_path),
                           trusted_source="provided")
    assert report["status"] == "FAILED"
    assert any("references missing evidence" in e for e in report["audit_chain"]["errors"])
    for field, value in (("object_id", "f" * 32), ("mime", "application/pdf")):
        bad = copy.deepcopy(bundle)
        bad["evidence"][0][field] = value
        r = verify_bundle(bad, trusted_keys=load_trusted_keys(keys.keyring_path),
                          trusted_source="provided")
        assert r["status"] == "FAILED", field


def test_bundle_invalid_signature_is_failed_even_with_bundle_keys(client):
    _, _, bundle = _bundle_case(client)
    bundle["checkpoints"][0]["signature"] = bundle["checkpoints"][0]["signature"][:-4] + "AAAA"
    report = verify_bundle(bundle, trusted_keys=None, trusted_source="bundle")
    assert report["components"]["checkpoints"] == "FAILED"
    assert report["status"] == "FAILED"


def test_unavailable_blockchain_does_not_hide_local_failure(client, keys):
    _, _, bundle = _bundle_case(client)
    bundle["events"][1]["payload"]["data"]["category"] = "Forged"
    bundle["anchors"] = {"mode": "offline_test_chain", "network": "offline-test-chain",
                         "registry_address": "", "records": []}
    report = verify_bundle(bundle, trusted_keys=load_trusted_keys(keys.keyring_path),
                           trusted_source="provided")
    assert report["components"]["audit_chain"] == "FAILED"
    assert report["status"] == "FAILED"


def test_tail_truncation_with_and_without_checkpoint(client, keys):
    _, _, bundle = _bundle_case(client)
    truncated = copy.deepcopy(bundle)
    truncated["events"].pop()
    # With an external signed checkpoint: truncation breaks the checkpoint and is FAILED.
    report = verify_bundle(truncated, trusted_keys=load_trusted_keys(keys.keyring_path),
                           trusted_source="provided")
    assert report["status"] == "FAILED"
    assert any("not in bundle event chain" in e for e in report["checkpoints"]["errors"])
    # Without any checkpoint or external anchor, a truncated tail is indistinguishable from the
    # original chain (documented limitation). The verifier does not pretend it is anchored.
    no_cp = copy.deepcopy(truncated)
    no_cp["checkpoints"] = []
    no_cp["anchors"] = {"mode": "offline_test_chain", "network": "offline-test-chain",
                        "registry_address": "", "records": []}
    report2 = verify_bundle(no_cp, trusted_keys=load_trusted_keys(keys.keyring_path),
                            trusted_source="provided")
    assert report2["components"]["audit_chain"] == "VERIFIED"
    assert report2["components"]["checkpoints"] == "UNVERIFIED"
    assert report2["status"] == "UNVERIFIED"


def test_offline_mode_never_reports_fabricated_anchor_references(client):
    case_id, token = submit(client)
    info, _, _ = upload_vault(client, case_id, token)
    ev_id = info["evidence_id"]
    view = client.get(f"/audit/cases/{case_id}/verify", headers=auth(token)).json()
    assert view["verification_status"] == "NOT_ANCHORED"
    assert all(e["status"] != "verified" for e in view["events"])
    receipts = client.get(f"/audit/cases/{case_id}/receipts", headers=auth(token)).json()
    assert all((r["anchor_tx"] in (None, "")) and (r["explorer_url"] in (None, ""))
               for r in receipts)
    hr_audit = client.get(f"/hr/audit?case_id={case_id}", headers=STAFF_SARAH).json()
    assert hr_audit
    assert all(e["txHash"] == "" and e["blockNumber"] == 0 for e in hr_audit)
    assert all(e["verificationStatus"] == "pending_verification" for e in hr_audit)
    bundle = client.get(f"/hr/cases/{case_id}/verification-bundle", headers=STAFF_ELENA).json()
    assert bundle["anchors"]["mode"] == "offline_test_chain"
    assert all(r["tx_hash"] == "" and r["external"] is False
               for r in bundle["anchors"]["records"])
    verify_ev = client.get(f"/hr/cases/{case_id}/evidence/{ev_id}/verify", headers=STAFF_ELENA).json()
    assert verify_ev["verificationStatus"] == "NOT_ANCHORED"
    assert verify_ev["anchorStatus"] == "pending_anchor"
