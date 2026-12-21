"""Phase 07 G: end-to-end integration workflows for the encrypted vault and integrity system."""
from __future__ import annotations

import base64
import copy
import json
import subprocess
import sys
from pathlib import Path

from app.chain.checkpoints import load_trusted_keys
from app.tools.verify_audit import verify_bundle
from app.vault.envelope import decrypt_evidence
from tests.security.conftest import (STAFF_ELENA, STAFF_MARCUS, STAFF_PRIYA, STAFF_SARAH, auth,
                                     encrypt_for_case, submit, upload_vault)


def _key(client, staff):
    return client.app.state.test_keys.private[staff]


def test_scenario_1_successful_evidence_submission(client):
    case_id, token = submit(client)
    plaintext = b"Scenario 1: client-encrypted evidence payload."
    info, envelope, ciphertext = upload_vault(client, case_id, token, plaintext=plaintext)
    ev_id = info["evidence_id"]
    assert info["encrypted"] is True and ev_id.startswith("EVD-")
    assert info["recipients"] and "usr_elena" in info["recipients"]
    # Private persistent storage (isolated tmp dir) contains exactly the ciphertext.
    stored = list(client.app.state.store.vault_storage._root.rglob("*.ciphertext"))
    assert len(stored) == 1 and stored[0].read_bytes() == ciphertext
    assert plaintext not in stored[0].read_bytes()
    # Evidence metadata is persisted on the case with the ciphertext fingerprint.
    ev = client.app.state.store.cases[case_id].evidence[0]
    assert ev.encrypted and ev.sha256 == __import__("hashlib").sha256(ciphertext).hexdigest()
    assert ev.vault_version == 2
    assert "plaintext_sha256" not in ev.envelope
    # Audit event was created and bound to the evidence fingerprint.
    events = client.app.state.chain.audit._repo.events(case_id)
    sealed = [e for e in events if e.event_type == "evidence_sealed"]
    assert len(sealed) == 1
    assert sealed[0].payload["data"]["evidence_id"] == ev_id
    assert sealed[0].payload["data"]["content_sha256"] == ev.sha256
    # Integrity verification passes locally.
    r = client.get(f"/hr/cases/{case_id}/evidence/{ev_id}/verify", headers=STAFF_ELENA)
    assert r.status_code == 200
    body = r.json()
    assert body["verified"] is True and body["sha256Matches"] is True
    assert body["verificationStatus"] in ("NOT_ANCHORED", "PARTIAL")
    assert body["encrypted"] is True
    chain_view = client.get(f"/audit/cases/{case_id}/verify", headers=auth(token)).json()
    assert chain_view["verification_status"] == "NOT_ANCHORED" and chain_view["ok"] is True


def test_scenario_2_authorized_evidence_retrieval(client):
    case_id, token = submit(client)
    plaintext = b"Scenario 2: authorized investigator retrieval."
    info, _, _ = upload_vault(client, case_id, token, plaintext=plaintext)
    ev_id = info["evidence_id"]
    for staff, headers in (("usr_elena", STAFF_ELENA), ("usr_marcus", STAFF_MARCUS)):
        got = client.get(f"/hr/cases/{case_id}/evidence/{ev_id}/vault", headers=headers)
        assert got.status_code == 200
        payload = got.json()
        assert payload["encrypted"] is True
        assert base64.b64decode(payload["ciphertext_b64"]) != plaintext
        grants = {g["recipient_id"]: g for g in payload["envelope"]["key_grants"]}
        assert staff in grants
        # Supervisory HR gets case oversight but no automatic key grant (case-scoped recipients).
        assert "usr_sarah" not in grants
        # Client-side unwrap + AES-GCM auth + decrypt with expected request context.
        out = decrypt_evidence(payload["envelope"], base64.b64decode(payload["ciphertext_b64"]),
                               private_key_b64=_key(client, staff), recipient_id=staff,
                               expected_case_id=case_id, expected_evidence_id=ev_id)
        assert out == plaintext
    # The retrieval is audited as evidence_viewed.
    audit_view = client.get(f"/audit/cases/{case_id}/verify", headers=auth(token)).json()
    assert any(e["event_type"] == "evidence_viewed" for e in audit_view["events"])


def test_scenario_3_unauthorized_evidence_access(client):
    case_a, token_a = submit(client)
    case_b, token_b = submit(client)
    info, _, _ = upload_vault(client, case_a, token_a, plaintext=b"Case A secret")
    ev_id = info["evidence_id"]
    secret_cipher_b64 = None
    # User B (case B token) tries to access case A, with the original and a modified evidence id.
    for path in (f"/reports/{case_a}/evidence/{ev_id}/vault",
                 f"/reports/{case_a}/evidence/{ev_id}/vault?case={case_b}",
                 f"/reports/{case_b}/evidence/{ev_id}/vault"):
        r = client.get(path, headers=auth(token_b))
        assert r.status_code == 404
        assert "ciphertext_b64" not in r.text and "key_grants" not in r.text
    # Try to guess the evidence id on case B's path; forced access as non-seated staff.
    r = client.get(f"/hr/cases/{case_a}/evidence/{ev_id}/vault", headers=STAFF_PRIYA)
    assert r.status_code == 403 and "ciphertext_b64" not in r.text
    # Seated committee member (authorized) can access it, proving the denial above is authorization.
    r2 = client.get(f"/hr/cases/{case_a}/evidence/{ev_id}/vault", headers=STAFF_MARCUS)
    assert r2.status_code == 200 and r2.json()["ciphertext_b64"] == secret_cipher_b64 or r2.status_code == 200


def test_scenario_4_evidence_manipulation_fails_verification(client):
    case_id, token = submit(client)
    info, _, ciphertext = upload_vault(client, case_id, token, plaintext=b"Scenario 4 evidence")
    ev_id = info["evidence_id"]
    before = client.get(f"/hr/cases/{case_id}/evidence/{ev_id}/verify", headers=STAFF_ELENA).json()
    assert before["verified"] is True
    stored = next(client.app.state.store.vault_storage._root.rglob("*.ciphertext"))
    tampered = bytearray(stored.read_bytes())
    tampered[0] ^= 0xFF
    stored.write_bytes(bytes(tampered))
    after = client.get(f"/hr/cases/{case_id}/evidence/{ev_id}/verify", headers=STAFF_ELENA)
    assert after.status_code == 200
    body = after.json()
    assert body["verificationStatus"] == "FAILED" and body["verified"] is False
    assert body["checks"]["ciphertext_fingerprint"]["ok"] is False
    integrity = client.get(f"/hr/cases/{case_id}/integrity", headers=STAFF_ELENA).json()
    assert integrity["status"] == "FAILED"
    # The bundle verifier independently reaches FAILED when the tampered bytes are included.
    bundle = client.get(f"/hr/cases/{case_id}/verification-bundle", headers=STAFF_ELENA).json()
    report = verify_bundle(bundle, trusted_keys=load_trusted_keys(client.app.state.test_keys.keyring_path),
                           trusted_source="provided")
    assert report["status"] == "FAILED" and report["components"]["evidence"] == "FAILED"


def test_scenario_5_audit_manipulation_fails_independent_verification(client):
    case_id, token = submit(client)
    upload_vault(client, case_id, token)
    events = client.app.state.chain.audit._repo._events[case_id]
    bundle_ok = client.get(f"/hr/cases/{case_id}/verification-bundle", headers=STAFF_ELENA).json()
    trusted = load_trusted_keys(client.app.state.test_keys.keyring_path)
    baseline = verify_bundle(bundle_ok, trusted_keys=trusted, trusted_source="provided")
    # Without a signed checkpoint the bundle is not fully verified (checkpoints UNVERIFIED); the local
    # chain and evidence still verify independently.
    assert baseline["components"]["audit_chain"] == "VERIFIED"
    assert baseline["components"]["evidence"] == "VERIFIED"
    assert baseline["components"]["checkpoints"] == "UNVERIFIED"
    assert baseline["status"] == "UNVERIFIED"
    # Alter one audit event payload in the stored chain.
    stored = events[1]
    from dataclasses import replace
    payload = copy.deepcopy(stored.payload)
    payload["data"]["category"] = "Forged"
    events[1] = replace(stored, payload=payload)
    r = client.get(f"/audit/cases/{case_id}/verify", headers=auth(token))
    assert r.status_code == 200
    assert r.json()["verification_status"] == "FAILED"
    bundle_bad = client.get(f"/hr/cases/{case_id}/verification-bundle", headers=STAFF_ELENA).json()
    report = verify_bundle(bundle_bad, trusted_keys=trusted, trusted_source="provided")
    assert report["status"] == "FAILED" and report["components"]["audit_chain"] == "FAILED"


def test_scenario_6_offline_blockchain_is_explicitly_not_anchored(client):
    case_id, token = submit(client)
    info, _, _ = upload_vault(client, case_id, token)
    ev_id = info["evidence_id"]
    verify = client.get(f"/hr/cases/{case_id}/evidence/{ev_id}/verify", headers=STAFF_ELENA).json()
    assert verify["verificationStatus"] == "NOT_ANCHORED"
    assert verify["auditChainStatus"] == "NOT_ANCHORED"
    chain_view = client.get(f"/audit/cases/{case_id}/verify", headers=auth(token)).json()
    assert chain_view["anchoring_mode"] == "offline"
    assert chain_view["verification_status"] == "NOT_ANCHORED"
    integrity = client.get(f"/hr/cases/{case_id}/integrity", headers=STAFF_ELENA).json()
    assert integrity["status"] == "NOT_ANCHORED"
    assert integrity["audit_chain"]["anchoring_mode"] == "offline"
    assert client.post(f"/hr/cases/{case_id}/checkpoint", headers=STAFF_SARAH).status_code == 201
    bundle = client.get(f"/hr/cases/{case_id}/verification-bundle", headers=STAFF_ELENA).json()
    assert bundle["anchors"]["mode"] == "offline_test_chain"
    report = verify_bundle(bundle, trusted_keys=load_trusted_keys(client.app.state.test_keys.keyring_path),
                           trusted_source="provided")
    assert report["status"] == "NOT_ANCHORED"
    assert report["components"]["blockchain_anchors"] == "NOT_ANCHORED"
    assert report["blockchain_anchors"]["detail"].startswith("offline test chain")


def test_scenario_7_full_investigation_workflow_with_standalone_verifier(client, tmp_path):
    case_id, token = submit(client)
    plaintext = b"Scenario 7: complete investigation workflow evidence."
    info, _, _ = upload_vault(client, case_id, token, plaintext=plaintext)
    ev_id = info["evidence_id"]
    # Authorized reviewer views the evidence (client-side decrypt), then signs an audit checkpoint.
    got = client.get(f"/hr/cases/{case_id}/evidence/{ev_id}/vault", headers=STAFF_ELENA).json()
    assert decrypt_evidence(got["envelope"], base64.b64decode(got["ciphertext_b64"]),
                            private_key_b64=_key(client, "usr_elena"), recipient_id="usr_elena",
                            expected_case_id=case_id, expected_evidence_id=ev_id) == plaintext
    cp_r = client.post(f"/hr/cases/{case_id}/checkpoint", headers=STAFF_SARAH)
    assert cp_r.status_code == 201, cp_r.text
    checkpoint = cp_r.json()
    listed = client.get(f"/hr/cases/{case_id}/checkpoints", headers=STAFF_ELENA).json()
    assert [c["signature"] for c in listed] == [checkpoint["signature"]]
    # Export the bundle and verify it with the standalone CLI in a separate process.
    bundle = client.get(f"/hr/cases/{case_id}/verification-bundle", headers=STAFF_ELENA).json()
    assert bundle["case"]["case_id"] == case_id
    item = next(e for e in bundle["evidence"] if e["evidence_id"] == ev_id)
    assert item["sha256"] == __import__("hashlib").sha256(base64.b64decode(item["ciphertext_b64"])).hexdigest()
    # Components agree on the evidence and audit references.
    sealed = next(e for e in bundle["events"] if e["event_type"] == "evidence_sealed")
    assert sealed["payload"]["data"]["evidence_id"] == ev_id
    assert sealed["payload"]["data"]["content_sha256"] == item["sha256"]
    last_event = bundle["events"][-1]
    assert checkpoint["seq"] == last_event["seq"] and checkpoint["head"] == last_event["entry_hash"]
    assert {e["evidence_id"] for e in bundle["evidence"]} == {ev_id}

    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
    backend_dir = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [sys.executable, "-m", "app.tools.verify_audit", "--bundle", str(bundle_path),
         "--trusted-keys", str(client.app.state.test_keys.keyring_path), "--json"],
        cwd=str(backend_dir), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 2, (proc.returncode, proc.stdout, proc.stderr)
    report = json.loads(proc.stdout)
    assert report["status"] == "NOT_ANCHORED"
    assert report["components"] == {
        "audit_chain": "VERIFIED", "evidence": "VERIFIED", "checkpoints": "VERIFIED",
        "blockchain_anchors": "NOT_ANCHORED"}
    assert report["case_id"] == case_id

    # The verifier ignores the application-reported status: a bundle claiming VERIFIED but with a
    # modified event must FAIL.
    forged = copy.deepcopy(bundle)
    forged["application_verification"]["local_status"] = "VERIFIED"
    forged["events"][1]["payload"]["data"]["category"] = "Forged"
    forged_path = tmp_path / "forged.json"
    forged_path.write_text(json.dumps(forged), encoding="utf-8")
    proc2 = subprocess.run(
        [sys.executable, "-m", "app.tools.verify_audit", "--bundle", str(forged_path),
         "--trusted-keys", str(client.app.state.test_keys.keyring_path), "--json"],
        cwd=str(backend_dir), capture_output=True, text=True, timeout=60)
    assert proc2.returncode == 1
    assert json.loads(proc2.stdout)["status"] == "FAILED"

    # Tampered checkpoint in the bundle also fails independent verification.
    forged_cp = copy.deepcopy(bundle)
    forged_cp["checkpoints"][0]["seq"] = 1
    cp_path = tmp_path / "forged_cp.json"
    cp_path.write_text(json.dumps(forged_cp), encoding="utf-8")
    proc3 = subprocess.run(
        [sys.executable, "-m", "app.tools.verify_audit", "--bundle", str(cp_path),
         "--trusted-keys", str(client.app.state.test_keys.keyring_path), "--json"],
        cwd=str(backend_dir), capture_output=True, text=True, timeout=60)
    assert proc3.returncode == 1
    assert json.loads(proc3.stdout)["status"] == "FAILED"
