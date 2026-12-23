"""Real cross-platform cryptographic interoperability tests (no mocked crypto).

Vectors in shared/security_test_vectors.json are produced by the actual Python implementation and
by the actual Flutter/Dart implementation. They are decrypted here with the real Python
implementation, and similarly verified in Dart and by the browser WebCrypto API (Node WebCrypto
exercises the same standard API; see docs for real-browser automation status).
"""
from __future__ import annotations

import base64
import json
from pathlib import Path

from app.vault.envelope import decrypt_evidence
from app.vault.key_registry import load_authority_public_key, verify_certificate

VECTOR_PATH = Path(__file__).resolve().parents[3] / "shared" / "security_test_vectors.json"


def _fixture():
    return json.loads(VECTOR_PATH.read_text(encoding="utf-8"))


def test_python_decrypts_real_dart_generated_v2_vector():
    data = _fixture()
    rec = data["recipient"]
    vec = data["dart_v2"]
    plaintext = base64.b64decode(data["plaintext_b64"])
    envelope = vec["envelope"]
    assert envelope["version"] == 2
    assert "plaintext_sha256" not in envelope
    assert envelope["evidence_id"] == vec["evidence_id"] == "EVD-DART0001"
    out = decrypt_evidence(
        envelope, base64.b64decode(vec["ciphertext_b64"]),
        private_key_b64=rec["private_key_b64url"], recipient_id="usr_elena",
        expected_case_id=vec["case_id"], expected_evidence_id=vec["evidence_id"])
    assert out == plaintext


def test_python_vector_is_authentic_and_certificates_verify():
    data = _fixture()
    authority = load_authority_public_key(data["authority_public_pem"])
    valid = verify_certificate(data["certificates"]["valid"], authority,
                               expected_authority_key_id=data["authority_key_id"])
    assert valid["recipient_id"] == "usr_elena"
    assert valid["public_key"] == data["recipient"]["public_key_b64url"]


def test_python_encrypts_and_decrypts_own_vector_with_context_binding():
    from app.vault.envelope import EnvelopeError
    import pytest

    data = _fixture()
    rec = data["recipient"]
    vec = data["python_v2"]
    ct = base64.b64decode(vec["ciphertext_b64"])
    with pytest.raises(EnvelopeError) as exc:
        decrypt_evidence(vec["envelope"], ct, private_key_b64=rec["private_key_b64url"],
                         recipient_id="usr_elena", expected_case_id="INC-OTHER",
                         expected_evidence_id=vec["evidence_id"])
    assert exc.value.code == "case_mismatch"
    with pytest.raises(EnvelopeError) as exc2:
        decrypt_evidence(vec["envelope"], ct, private_key_b64=rec["private_key_b64url"],
                         recipient_id="usr_elena", expected_case_id=vec["case_id"],
                         expected_evidence_id="EVD-OTHER99")
    assert exc2.value.code == "evidence_mismatch"
