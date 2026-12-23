"""Phase 07 A + remediation: encryption attack simulations against the evidence vault (v2)."""
from __future__ import annotations

import base64
import hashlib
import json

import pytest

from app.vault.envelope import (EnvelopeError, canonical_aad, decrypt_evidence, encrypt_evidence,
                                validate_envelope)
from app.vault.keys import generate_recipient_keypair
from tests.security.conftest import (STAFF_ELENA, STAFF_MARCUS, STAFF_SARAH, auth, encrypt_for_case,
                                     recipient_keys, submit, upload_vault)

CASE = "INC-1"


def _keys():
    priv, pub = generate_recipient_keypair()
    return priv, [("usr_elena", "recipient-usr_elena-1", pub, 1)]


def _make(plaintext=b"confidential evidence bytes", case_id=CASE, **over):
    priv, rec = _keys()
    envelope, ciphertext = encrypt_evidence(plaintext, case_id=case_id, mime="text/plain",
                                            recipients=rec, **over)
    return priv, envelope, ciphertext


def _dec(priv, envelope, ciphertext, recipient="usr_elena", **over):
    return decrypt_evidence(envelope, ciphertext, private_key_b64=priv, recipient_id=recipient,
                            expected_case_id=over.pop("case_id", CASE),
                            expected_evidence_id=over.pop("evidence_id", envelope["evidence_id"]),
                            **over)


def test_wrong_key_fails_decryption():
    _, envelope, ciphertext = _make()
    wrong_priv, _ = generate_recipient_keypair()
    with pytest.raises(EnvelopeError) as exc:
        _dec(wrong_priv, envelope, ciphertext)
    assert exc.value.code == "key_unwrap_failed"


def test_modified_ciphertext_is_rejected():
    priv, envelope, ciphertext = _make()
    tampered = bytearray(ciphertext)
    tampered[0] ^= 0xFF
    with pytest.raises(EnvelopeError):
        _dec(priv, envelope, bytes(tampered))
    forged = dict(envelope)
    forged["ciphertext_sha256"] = hashlib.sha256(bytes(tampered)).hexdigest()
    with pytest.raises(EnvelopeError) as exc:
        _dec(priv, forged, bytes(tampered))
    assert exc.value.code == "authentication_failed"


def test_modified_authentication_tag_is_rejected():
    priv, envelope, ciphertext = _make()
    tampered = bytearray(ciphertext)
    tampered[-1] ^= 0x01  # last byte is part of the GCM tag
    forged = dict(envelope)
    forged["ciphertext_sha256"] = hashlib.sha256(bytes(tampered)).hexdigest()
    with pytest.raises(EnvelopeError) as exc:
        _dec(priv, forged, bytes(tampered))
    assert exc.value.code == "authentication_failed"


def test_nonce_mismatch_is_rejected():
    priv, envelope, ciphertext = _make()
    bad = dict(envelope)
    bad["nonce"] = base64.urlsafe_b64encode(b"\x00" * 12).decode().rstrip("=")
    with pytest.raises(EnvelopeError) as exc:
        _dec(priv, bad, ciphertext)
    assert exc.value.code == "authentication_failed"


def test_aad_mismatch_is_rejected():
    priv, envelope, ciphertext = _make()
    for field, value in [("mime", "application/pdf"), ("object_id", "a" * 32),
                         ("plaintext_size", envelope["plaintext_size"] + 1),
                         ("plaintext_commitment", "0" * 64)]:
        bad = dict(envelope)
        bad[field] = value
        with pytest.raises(EnvelopeError):
            _dec(priv, bad, ciphertext)
    # Case and evidence mismatches are rejected by client context binding.
    for field, value in [("case_id", "INC-OTHER"), ("evidence_id", "EVD-DEADBEEF")]:
        bad = dict(envelope)
        bad[field] = value
        with pytest.raises(EnvelopeError):
            _dec(priv, bad, ciphertext)


def test_key_id_and_display_name_modification_rejected():
    priv, envelope, ciphertext = _make(display_name="report.txt")
    for field, value in [("key_id", "dek-forged-id"), ("display_name", "other.txt"),
                         ("display_name", "other.pdf")]:
        bad = dict(envelope)
        bad[field] = value
        with pytest.raises(EnvelopeError) as exc:
            _dec(priv, bad, ciphertext)
        assert exc.value.code == "authentication_failed"


def test_display_name_change_with_recomputed_envelope_no_longer_authenticates():
    priv, envelope, ciphertext = _make(display_name="report.txt")
    bad = {**envelope, "display_name": "../../forged.pdf", "key_id": "dek-forged"}
    with pytest.raises(EnvelopeError):
        decrypt_evidence(bad, ciphertext, private_key_b64=priv, recipient_id="usr_elena",
                         expected_case_id=CASE, expected_evidence_id=envelope["evidence_id"])


def test_recipient_and_key_version_substitution_rejected():
    priv, envelope, ciphertext = _make()
    # Add a forged grant for another recipient copied from the real one: recipient is bound in key-wrap AAD.
    forged_grant = {**envelope["key_grants"][0], "recipient_id": "usr_attacker"}
    bad = {**envelope, "key_grants": envelope["key_grants"] + [forged_grant]}
    with pytest.raises(EnvelopeError) as exc:
        decrypt_evidence(bad, ciphertext, private_key_b64=priv, recipient_id="usr_attacker",
                         expected_case_id=CASE, expected_evidence_id=envelope["evidence_id"])
    assert exc.value.code == "key_unwrap_failed"
    # Changing key_version for the real grant invalidates the wrapped key AAD.
    bad_version = {**envelope, "key_grants": [{**envelope["key_grants"][0], "key_version": 2}]}
    with pytest.raises(EnvelopeError) as exc2:
        _dec(priv, bad_version, ciphertext)
    assert exc2.value.code == "key_unwrap_failed"


def test_plaintext_sha256_not_disclosed_in_new_envelopes():
    plaintext = b"known confidential sentence"
    _, envelope, _ = _make(plaintext)
    assert "plaintext_sha256" not in envelope
    digest = hashlib.sha256(plaintext).hexdigest()
    assert digest not in json.dumps(envelope)
    assert plaintext not in json.dumps(envelope).encode()
    assert envelope["version"] == 2
    assert "plaintext_commitment" in envelope and envelope["plaintext_commitment"] != digest


def test_modified_display_name_commitment_substitution_rejected():
    priv, envelope, ciphertext = _make()
    # Commitments are keyed with a DEK-derived key; replacing it breaks AAD and verification.
    bad = {**envelope, "plaintext_commitment": "f" * 64}
    with pytest.raises(EnvelopeError) as exc:
        _dec(priv, bad, ciphertext)
    assert exc.value.code == "authentication_failed"


def test_legacy_v1_envelopes_remain_readable():
    priv, rec = _keys()
    envelope, ciphertext = encrypt_evidence(b"legacy evidence", case_id=CASE, mime="text/plain",
                                            recipients=rec, version=1)
    assert envelope["version"] == 1 and "plaintext_sha256" in envelope
    out = decrypt_evidence(envelope, ciphertext, private_key_b64=priv, recipient_id="usr_elena")
    assert out == b"legacy evidence"
    # New upload path rejects legacy v1 envelopes.
    with pytest.raises(EnvelopeError) as exc:
        validate_envelope(envelope, case_id=CASE, ciphertext=ciphertext, allow_legacy=False)
    assert exc.value.code == "unsupported_version"


def test_invalid_encryption_metadata_is_rejected():
    priv, envelope, ciphertext = _make()
    cases = {
        "missing_field": {k: v for k, v in envelope.items() if k != "nonce"},
        "extra_field": {**envelope, "injected": True},
        "short_nonce": {**envelope, "nonce": base64.urlsafe_b64encode(b"x" * 8).decode()},
        "long_nonce": {**envelope, "nonce": base64.urlsafe_b64encode(b"x" * 16).decode()},
        "bad_hash": {**envelope, "ciphertext_sha256": "0" * 64},
        "bad_length": {**envelope, "ciphertext_length": len(ciphertext) + 1},
        "bad_object": {**envelope, "object_id": "../../etc/passwd"},
        "bad_evidence": {**envelope, "evidence_id": "not-an-id"},
        "bad_size": {**envelope, "plaintext_size": -1},
        "sha_field": {**envelope, "plaintext_sha256": "0" * 64},
    }
    for name, bad in cases.items():
        with pytest.raises(EnvelopeError):
            validate_envelope(bad, case_id="INC-1", ciphertext=ciphertext)


def test_unsupported_versions_and_algorithms_rejected():
    priv, envelope, ciphertext = _make()
    with pytest.raises(EnvelopeError) as exc:
        validate_envelope({**envelope, "version": 3}, case_id="INC-1", ciphertext=ciphertext)
    assert exc.value.code == "unsupported_version"
    with pytest.raises(EnvelopeError) as exc:
        validate_envelope({**envelope, "version": 99}, case_id="INC-1", ciphertext=ciphertext)
    assert exc.value.code == "unsupported_version"
    with pytest.raises(EnvelopeError) as exc:
        validate_envelope({**envelope, "format": "custom"}, case_id="INC-1", ciphertext=ciphertext)
    assert exc.value.code == "unsupported_format"
    with pytest.raises(EnvelopeError) as exc:
        validate_envelope({**envelope, "algorithm": "ROT13"}, case_id="INC-1", ciphertext=ciphertext)
    assert exc.value.code == "unsupported_algorithm"


def test_missing_key_envelope_rejected():
    _, envelope, ciphertext = _make()
    with pytest.raises(EnvelopeError) as exc:
        validate_envelope({**envelope, "key_grants": []}, case_id="INC-1", ciphertext=ciphertext)
    assert exc.value.code == "missing_key_envelope"
    with pytest.raises(EnvelopeError) as exc:
        encrypt_evidence(b"data", case_id="INC-1", mime="text/plain", recipients=[])
    assert exc.value.code == "recipient_keys_unavailable"


def test_tampered_encrypted_manifest_is_detected():
    priv, envelope, ciphertext = _make()
    bad = {**envelope, "object_id": "a" * 32}
    validate_envelope(bad, case_id="INC-1", ciphertext=ciphertext)
    with pytest.raises(EnvelopeError) as exc:
        _dec(priv, bad, ciphertext)
    assert exc.value.code == "authentication_failed"


def test_client_rejects_cross_case_and_cross_evidence_substitution():
    priv, envelope, ciphertext = _make()
    with pytest.raises(EnvelopeError) as exc:
        decrypt_evidence(envelope, ciphertext, private_key_b64=priv, recipient_id="usr_elena",
                         expected_case_id="INC-OTHER", expected_evidence_id=envelope["evidence_id"])
    assert exc.value.code == "case_mismatch"
    with pytest.raises(EnvelopeError) as exc2:
        decrypt_evidence(envelope, ciphertext, private_key_b64=priv, recipient_id="usr_elena",
                         expected_case_id=CASE, expected_evidence_id="EVD-OTHER0001")
    assert exc2.value.code == "evidence_mismatch"
    with pytest.raises(EnvelopeError) as exc3:
        decrypt_evidence(envelope, ciphertext, private_key_b64=priv, recipient_id="usr_elena")
    assert exc3.value.code == "context_required"


def test_reusing_encrypted_object_on_another_case_is_rejected(client):
    case_a, token_a = submit(client)
    case_b, token_b = submit(client)
    envelope, ciphertext = encrypt_for_case(client, case_a, token_a, b"case A secret")
    r = client.post(f"/reports/{case_b}/evidence/vault", headers=auth(token_b),
                    data={"envelope": json.dumps(envelope)},
                    files={"file": ("c.txt", ciphertext, "application/octet-stream")})
    assert r.status_code == 422 and r.json()["detail"]["reason"] == "case_mismatch"
    forged = {**envelope, "case_id": case_b}
    r2 = client.post(f"/reports/{case_b}/evidence/vault", headers=auth(token_b),
                     data={"envelope": json.dumps(forged)},
                     files={"file": ("c.txt", ciphertext, "application/octet-stream")})
    assert r2.status_code == 201
    ev_id = r2.json()["evidence_id"]
    got = client.get(f"/hr/cases/{case_b}/evidence/{ev_id}/vault", headers=STAFF_ELENA).json()
    with pytest.raises(EnvelopeError) as exc:
        decrypt_evidence(got["envelope"], base64.b64decode(got["ciphertext_b64"]),
                         private_key_b64=_key_for(client, "usr_elena"), recipient_id="usr_elena",
                         expected_case_id=case_b, expected_evidence_id=ev_id)
    assert exc.value.code in ("authentication_failed", "key_unwrap_failed")


def _key_for(client, staff):
    return client.app.state.test_keys.private[staff]


def test_uploaded_storage_object_contains_ciphertext_not_plaintext(client):
    case_id, token = submit(client)
    plaintext = b"TOP-SECRET-PLAINTEXT-MARKER-12345"
    info, envelope, ciphertext = upload_vault(client, case_id, token, plaintext=plaintext)
    stored = next((client.app.state.store.vault_storage._root).rglob("*.ciphertext"))
    stored_bytes = stored.read_bytes()
    assert plaintext not in stored_bytes
    assert stored_bytes == ciphertext
    assert b"TOP-SECRET" not in json.dumps(info).encode()
    assert hashlib.sha256(plaintext).hexdigest() not in json.dumps(envelope)


def test_plaintext_not_exposed_in_api_responses_or_audit(client):
    case_id, token = submit(client)
    marker = b"PLAINTEXT-LEAK-CANARY-98765"
    info, _, _ = upload_vault(client, case_id, token, plaintext=marker)
    ev_id = info["evidence_id"]
    for method, path, headers in [
        ("get", f"/reports/{case_id}", auth(token)),
        ("get", f"/hr/cases/{case_id}", STAFF_ELENA),
        ("get", f"/hr/cases/{case_id}/evidence/{ev_id}/vault", STAFF_ELENA),
        ("get", f"/hr/cases/{case_id}/evidence/{ev_id}/verify", STAFF_ELENA),
        ("get", f"/hr/audit?case_id={case_id}", STAFF_SARAH),
        ("get", f"/hr/cases/{case_id}/verification-bundle", STAFF_ELENA),
        ("get", "/health", {}),
    ]:
        r = getattr(client, method)(path, headers=headers)
        assert r.status_code == 200, (path, r.text)
        assert "PLAINTEXT-LEAK-CANARY" not in r.text, path


def test_manifest_rejected_for_unauthorized_recipient(client):
    case_id, token = submit(client)
    priv, pub = generate_recipient_keypair()
    envelope, ciphertext = encrypt_evidence(
        b"data", case_id=case_id, mime="text/plain",
        recipients=[("usr_priya_evil", "recipient-evil-1", pub, 1)])
    assert priv
    r = client.post(f"/reports/{case_id}/evidence/vault", headers=auth(token),
                    data={"envelope": json.dumps(envelope)},
                    files={"file": ("c.bin", ciphertext, "application/octet-stream")})
    assert r.status_code == 422 and r.json()["detail"]["reason"] == "unknown_recipient"


def test_aad_canonical_string_is_stable():
    a = canonical_aad("INC-1", "a" * 32, "text/plain", 5, "0" * 64)
    assert a == b"incognito-vault-v1|AES-256-GCM|case=INC-1|object=" + b"a" * 32 + \
        b"|mime=text/plain|size=5|plaintext_sha256=" + b"0" * 64
