"""Phase 07 F: API security regression tests for upload, retrieval, verification and audit routes."""
from __future__ import annotations

import json
import re

from fastapi.testclient import TestClient

from app.stub.main import create_app
from tests.security.conftest import (STAFF_ELENA, STAFF_SARAH, auth, make_env, submit, upload_vault)

FORBIDDEN_LEAKS = ("Traceback", ".py\", line", "private_key", "MDEyMzQ1", "BEGIN PRIVATE KEY",
                   "vault_private", "stored_location", "local_dev://")


def _assert_no_leak(text: str):
    for marker in FORBIDDEN_LEAKS:
        assert marker not in text, f"leaked {marker!r} in response"


def test_missing_and_invalid_authentication(client):
    case_id, token = submit(client)
    info, _, _ = upload_vault(client, case_id, token)
    ev_id = info["evidence_id"]
    # Reporter vault routes without credentials.
    cases = [
        ("get", f"/reports/{case_id}/vault-recipient-keys", {}),
        ("post", f"/reports/{case_id}/evidence/vault", {}),
        ("get", f"/reports/{case_id}/evidence/{ev_id}/vault", {}),
        ("get", f"/hr/cases/{case_id}/evidence/{ev_id}/vault", {}),
        ("get", f"/hr/cases/{case_id}/verification-bundle", {}),
        ("post", f"/hr/cases/{case_id}/checkpoint", {}),
        ("get", f"/hr/cases/{case_id}/integrity", {}),
        ("get", "/hr/audit", {}),
    ]
    for method, path, headers in cases:
        r = getattr(client, method)(path, headers=headers)
        assert r.status_code == 401, (path, r.status_code, r.text)
        _assert_no_leak(r.text)
    # Invalid bearer / wrong admin key.
    assert client.get(f"/reports/{case_id}/evidence/{ev_id}/vault",
                      headers=auth("bad-token")).status_code == 404
    assert client.get(f"/hr/cases/{case_id}/integrity",
                      headers={"X-Stub-Admin": "bad", "X-Staff-Id": "usr_elena"}).status_code == 401


def test_invalid_request_bodies_and_missing_fields(client):
    case_id, token = submit(client)
    h = auth(token)
    # Missing multipart fields.
    r = client.post(f"/reports/{case_id}/evidence/vault", headers=h)
    assert r.status_code == 422
    # Malformed JSON envelope.
    r2 = client.post(f"/reports/{case_id}/evidence/vault", headers=h,
                     data={"envelope": "[1,2,3]"},
                     files={"file": ("c.bin", b"abc", "application/octet-stream")})
    assert r2.status_code == 422 and r2.json()["detail"]["reason"] == "invalid_envelope"
    # Envelope is a JSON array / wrong types.
    r3 = client.post(f"/reports/{case_id}/evidence/vault", headers=h,
                     data={"envelope": "[]"},
                     files={"file": ("c.bin", b"abc", "application/octet-stream")})
    assert r3.status_code == 422
    # Unexpected content type: JSON body instead of multipart.
    r4 = client.post(f"/reports/{case_id}/evidence/vault", headers=h, json={"envelope": "{}"})
    assert r4.status_code == 422
    # Malformed JSON report submission.
    r5 = client.post("/reports", content=b"{not json", headers={"Content-Type": "application/json"})
    assert r5.status_code == 422
    _assert_no_leak(r5.text)
    # Missing required fields in report.
    r6 = client.post("/reports", json={"payload": "{}"})
    assert r6.status_code == 422
    # Verify / integrity with nonexistent ids.
    assert client.get("/hr/cases/INC-NOPE/integrity", headers=STAFF_ELENA).status_code == 404
    assert client.get(f"/hr/cases/{case_id}/evidence/EVD-NOPE/verify", headers=STAFF_ELENA).status_code == 404


def test_sensitive_error_responses_do_not_leak(client):
    case_id, token = submit(client)
    h = auth(token)
    for payload in ("invalid", "[]", "{\"format\":\"x\"}",
                    json.dumps({"format": "incognito.evidence.vault", "version": 1,
                                "algorithm": "AES-256-GCM", "case_id": case_id})):
        r = client.post(f"/reports/{case_id}/evidence/vault", headers=h, data={"envelope": payload},
                        files={"file": ("c.bin", b"secretbytes", "application/octet-stream")})
        assert r.status_code >= 400
        _assert_no_leak(r.text)
        assert "secretbytes" not in r.text
        assert str(client.app.state.store.vault_storage._root) not in r.text
    # Malformed query parameters / routes do not return stack traces.
    for path in ("/hr/cases/%00/integrity", "/audit/cases/%2e%2e/verify"):
        r = client.get(path, headers=STAFF_ELENA)
        assert r.status_code in (400, 401, 404, 422)
        _assert_no_leak(r.text)


def test_repeated_uploads_and_file_count_limit(client):
    case_id, token = submit(client)
    for i in range(5):
        upload_vault(client, case_id, token, plaintext=f"file {i}".encode())
    r = client.post(f"/reports/{case_id}/evidence/vault", headers=auth(token), data={"envelope": "{}"},
                    files={"file": ("c.bin", b"x" * 40, "application/octet-stream")})
    assert r.status_code == 413 and r.json()["detail"]["reason"] == "too_many_files"


def test_wrong_http_methods_and_unknown_routes(client):
    case_id, token = submit(client)
    info, _, _ = upload_vault(client, case_id, token)
    ev_id = info["evidence_id"]
    for method, path in [
        ("put", f"/hr/cases/{case_id}/evidence/{ev_id}/vault"),
        ("delete", f"/hr/cases/{case_id}/evidence/{ev_id}/vault"),
        ("post", f"/hr/cases/{case_id}/integrity"),
        ("delete", f"/hr/cases/{case_id}/checkpoint"),
        ("get", f"/reports/{case_id}/evidence/{ev_id}/vault/extra"),
    ]:
        r = getattr(client, method)(path, headers=STAFF_ELENA if path.startswith("/hr") else auth(token))
        assert r.status_code in (404, 405), (method, path, r.status_code)


def test_health_and_config_do_not_disclose_secrets(client):
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    text = json.dumps(body)
    _assert_no_leak(text)
    assert "adm" not in text
    # Vault config reports availability without private paths or key material.
    vault = body.get("vault", {})
    assert vault.get("production_storage") is False
    assert "storage_dir" not in vault and "keyring" not in json.dumps(vault).lower()


def test_production_requires_vault_storage_configuration(tmp_path, keys):
    """In production the vault must fail closed instead of using local dev storage."""
    from tests.security.conftest import make_env

    import pytest
    env = make_env(tmp_path, keys, APP_ENV="production", CHAIN_MODE="offline")
    # Production refuses to boot with offline chain or without Supabase configuration.
    with pytest.raises(RuntimeError):
        create_app(env)
    # The local dev storage provider is explicitly non-production.
    app_dev = create_app(make_env(tmp_path, keys))
    with TestClient(app_dev) as c:
        h = c.get("/health").json()
        assert h["vault"]["production_storage"] is False
        assert h["vault"]["storage_provider"] == "local_dev"


def test_oversized_json_request_rejected(client):
    case_id, token = submit(client)
    # Unexpected huge envelope string is parsed and rejected; no crash / stack trace.
    big = "A" * 200_000
    r = client.post(f"/reports/{case_id}/evidence/vault", headers=auth(token),
                    data={"envelope": big},
                    files={"file": ("c.bin", b"x" * 40, "application/octet-stream")})
    assert r.status_code == 422
    _assert_no_leak(r.text)


def test_all_error_messages_are_structured_json(client):
    case_id, token = submit(client)
    r = client.get(f"/reports/{case_id}/evidence/EVD-NOPE/vault", headers=auth(token))
    assert r.status_code == 404
    body = r.json()
    assert "detail" in body and isinstance(body["detail"], dict)
    assert re.fullmatch(r"[a-z_]+", body["detail"]["reason"])
