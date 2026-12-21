"""Phase 07 C: access-control and authorization tests (IDOR/BOLA)."""
from __future__ import annotations

import base64

from tests.security.conftest import (ADMIN, STAFF_ELENA, STAFF_MARCUS, STAFF_PRIYA, STAFF_SARAH, auth,
                                     submit, upload_vault)


def _vault_get(client, case_id, ev_id, headers):
    return client.get(f"/hr/cases/{case_id}/evidence/{ev_id}/vault", headers=headers)


def test_anonymous_access_to_evidence_denied(client):
    case_id, token = submit(client)
    info, _, _ = upload_vault(client, case_id, token)
    ev_id = info["evidence_id"]
    assert _vault_get(client, case_id, ev_id, {}).status_code == 401
    assert client.get(f"/hr/cases/{case_id}/evidence/{ev_id}/vault").status_code == 401
    assert client.get(f"/reports/{case_id}/evidence/{ev_id}/vault").status_code == 401
    assert client.get(f"/reports/{case_id}/evidence/{ev_id}/vault",
                      headers=auth("forged-token")).status_code == 404
    for r in (_vault_get(client, case_id, ev_id, {}),):
        assert "ciphertext_b64" not in r.text and "key_grants" not in r.text


def test_staff_outside_case_cannot_read_evidence_or_bundle(client):
    case_id, token = submit(client)
    info, _, _ = upload_vault(client, case_id, token)
    ev_id = info["evidence_id"]
    # usr_priya is a committee member not seated on this case.
    for headers in (STAFF_PRIYA, {"X-Stub-Admin": "adm", "X-Staff-Id": "usr_nobody"}):
        r = _vault_get(client, case_id, ev_id, headers)
        assert r.status_code in (401, 403)
        assert "ciphertext_b64" not in r.text
    assert client.get(f"/hr/cases/{case_id}/evidence/{ev_id}/verify", headers=STAFF_PRIYA).status_code == 403
    assert client.get(f"/hr/cases/{case_id}/verification-bundle", headers=STAFF_PRIYA).status_code == 403
    assert client.get(f"/hr/cases/{case_id}/integrity", headers=STAFF_PRIYA).status_code == 403
    assert client.get("/hr/audit", params={"case_id": case_id}, headers=STAFF_PRIYA).status_code == 403
    assert client.post(f"/hr/cases/{case_id}/checkpoint", headers=STAFF_PRIYA).status_code == 403


def test_assigned_staff_and_seated_committee_can_access(client):
    case_id, token = submit(client)
    info, _, _ = upload_vault(client, case_id, token)
    ev_id = info["evidence_id"]
    case = client.app.state.store.cases[case_id]
    # Elena is the assigned investigator; Marcus is a seated committee member.
    for headers in (STAFF_ELENA, STAFF_MARCUS):
        r = _vault_get(client, case_id, ev_id, headers)
        assert r.status_code == 200, r.text
        assert r.json()["evidence_id"] == ev_id
        assert set(r.json()["envelope"]["key_grants"][0]) >= {"recipient_id", "wrapped_key"}
    assert case.investigator_id == "usr_elena"
    assert "usr_marcus" in {m["member_id"] for m in case.committee}


def test_user_a_cannot_read_case_b_evidence(client):
    case_a, token_a = submit(client)
    case_b, token_b = submit(client)
    info, _, _ = upload_vault(client, case_a, token_a)
    ev_id = info["evidence_id"]
    # Reporter token of case B against case A path.
    r = client.get(f"/reports/{case_a}/evidence/{ev_id}/vault", headers=auth(token_b))
    assert r.status_code == 404
    assert "ciphertext_b64" not in r.text
    # Case B path with case A evidence id.
    r2 = client.get(f"/reports/{case_b}/evidence/{ev_id}/vault", headers=auth(token_b))
    assert r2.status_code == 404
    # Case B path with case A evidence id for staff who can see B but not A (cannot see A anyway).
    assert client.get(f"/hr/cases/{case_b}/evidence/{ev_id}/vault", headers=STAFF_ELENA).status_code == 404
    # Staff cannot access case A using a manipulated case id (404, not evidence).
    r3 = _vault_get(client, "INC-DOESNOTEXIST", ev_id, STAFF_ELENA)
    assert r3.status_code == 404 and "ciphertext_b64" not in r3.text


def test_malformed_and_manipulated_case_tokens(client):
    case_id, token = submit(client)
    info, _, _ = upload_vault(client, case_id, token)
    ev_id = info["evidence_id"]
    for bad in ("", " ", "Bearer", token + "x", token[:-1], "../" + token):
        r = client.get(f"/reports/{case_id}/evidence/{ev_id}/vault",
                       headers={"Authorization": f"Bearer {bad}"})
        assert r.status_code in (401, 404) and "ciphertext_b64" not in r.text


def test_forged_staff_headers_rejected(client):
    case_id, token = submit(client)
    info, _, _ = upload_vault(client, case_id, token)
    ev_id = info["evidence_id"]
    for headers in (
        {"X-Stub-Admin": "wrong", "X-Staff-Id": "usr_elena"},
        {"X-Staff-Id": "usr_elena"},
        {"X-Stub-Admin": "adm", "X-Staff-Id": "usr_doesnotexist"},
        {"X-Stub-Admin": "adm", "X-Staff-Id": ""},
        {"X-Stub-Admin": "adm"},
    ):
        r = _vault_get(client, case_id, ev_id, headers)
        assert r.status_code == 401, (headers, r.text)
        assert "ciphertext_b64" not in r.text
    # Client-supplied actor ids in bodies are not trusted for evidence access.
    r = client.get(f"/hr/cases/{case_id}/evidence/{ev_id}/vault", headers=ADMIN)
    assert r.status_code in (401, 403)


def test_revoked_committee_member_immediately_loses_access(client):
    case_id, token = submit(client)
    info, _, _ = upload_vault(client, case_id, token)
    ev_id = info["evidence_id"]
    case = client.app.state.store.cases[case_id]
    member = case.committee[0]["member_id"]
    assert _vault_get(client, case_id, ev_id, {"X-Stub-Admin": "adm", "X-Staff-Id": member}).status_code == 200
    # Simulate adjudicated revocation (same state change the challenge workflow makes).
    case.committee = [m for m in case.committee if m["member_id"] != member]
    if member not in case.revoked_ids:
        case.revoked_ids.append(member)
    r = _vault_get(client, case_id, ev_id, {"X-Stub-Admin": "adm", "X-Staff-Id": member})
    assert r.status_code == 403 and "Access Revoked" in r.text
    assert "ciphertext_b64" not in r.text
    # The revocation is recorded in the audit log.
    assert "access_revoked" in [e.event_type for e in client.app.state.chain.audit._repo.events(case_id)]
    mapped = [e["eventType"] for e in client.get(
        "/hr/audit", params={"case_id": case_id}, headers=STAFF_SARAH).json()]
    assert "access_denied_attempt" in mapped


def test_unauthorized_evidence_download_and_modification(client):
    case_id, token = submit(client)
    info, _, _ = upload_vault(client, case_id, token)
    ev_id = info["evidence_id"]
    # Legacy plaintext endpoint refuses vault evidence, even for authorized staff.
    r = client.get(f"/hr/cases/{case_id}/evidence/{ev_id}/file", headers=STAFF_ELENA)
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "client_side_decryption_required"
    assert "ciphertext_b64" not in r.text
    # Reporter token cannot retrieve via HR route; no auth bypass by method override.
    assert _vault_get(client, case_id, ev_id, auth(token)).status_code == 401
    for method in ("post", "put", "patch", "delete"):
        rr = getattr(client, method)(f"/hr/cases/{case_id}/evidence/{ev_id}/vault", headers=STAFF_ELENA)
        assert rr.status_code in (404, 405)
    # Another reporter cannot upload to this case.
    case_b, token_b = submit(client)
    from tests.security.conftest import encrypt_for_case
    env, ct = encrypt_for_case(client, case_b, token_b, b"x")
    import json
    r = client.post(f"/reports/{case_id}/evidence/vault", headers=auth(token_b),
                    data={"envelope": json.dumps({**env, "case_id": case_id})},
                    files={"file": ("c.bin", ct, "application/octet-stream")})
    assert r.status_code == 404


def test_unauthorized_audit_export_access(client):
    case_id, token = submit(client)
    upload_vault(client, case_id, token)
    # Reporter token does not grant HR audit/PDF export access.
    r = client.get(f"/hr/cases/{case_id}/export.pdf", headers=auth(token))
    assert r.status_code == 401
    r2 = client.get(f"/hr/cases/{case_id}/export.pdf", headers=STAFF_PRIYA)
    assert r2.status_code == 403
    r3 = client.get(f"/hr/cases/{case_id}/verification-bundle", headers=auth(token))
    assert r3.status_code == 401


def test_case_id_manipulation_does_not_bypass(client):
    case_id, token = submit(client)
    info, _, _ = upload_vault(client, case_id, token)
    ev_id = info["evidence_id"]
    # URL-encoded traversal or duplicate slashes do not reach another case.
    for path in (
        f"/hr/cases/{case_id}%2F..%2F{case_id}/evidence/{ev_id}/vault",
        f"/hr/cases/../cases/{case_id}/evidence/{ev_id}/vault",
        f"/hr/cases/{case_id}/evidence/{ev_id}%00/vault",
    ):
        r = client.get(path, headers=STAFF_PRIYA)
        assert r.status_code in (403, 404, 400, 422)
        assert "ciphertext_b64" not in r.text
