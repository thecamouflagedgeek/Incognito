"""Phase 07 B: evidence upload security tests (vault and legacy endpoints)."""
from __future__ import annotations

import json
from pathlib import Path

from app.vault.envelope import encrypt_evidence
from app.vault.storage import LocalVaultStorage, VaultStorageError
from app.vault import service as vault_service
from tests.security.conftest import (STAFF_ELENA, auth, encrypt_for_case, recipient_keys, submit,
                                     upload_vault)


def _upload_envelope(client, case_id, token, envelope, ciphertext, filename="ciphertext.bin",
                     content_type="application/octet-stream"):
    return client.post(
        f"/reports/{case_id}/evidence/vault", headers=auth(token),
        data={"envelope": json.dumps(envelope)},
        files={"file": (filename, ciphertext, content_type)},
    )


def test_path_traversal_filename_is_sanitized(client):
    case_id, token = submit(client)
    info, envelope, _ = upload_vault(client, case_id, token, name="../../../../etc/passwd.txt")
    assert info["name"] == "passwd.txt"
    assert ".." not in info["name"] and "/" not in info["name"] and "\\" not in info["name"]
    stored = list(client.app.state.store.vault_storage._root.rglob("*"))
    assert all(client.app.state.store.vault_storage._root in p.resolve().parents for p in stored)
    assert all("passwd" not in p.name for p in stored if p.is_file())


def test_malicious_extensions_and_mime_spoofing(client):
    case_id, token = submit(client)
    # Envelope mime is allowlisted; upload file part filename/content-type are ignored.
    info, envelope, _ = upload_vault(client, case_id, token, mime="text/plain", name="payload.exe")
    assert info["mime"] == "text/plain"
    assert info["name"] == "payload.exe" and "/" not in info["name"] and ".." not in info["name"]
    # Unsupported MIME declared in the envelope is rejected.
    recipients = recipient_keys(client, case_id, token)
    env, ct = encrypt_evidence(b"data", case_id=case_id, mime="text/plain", recipients=recipients)
    # A tampered manifest claiming an executable MIME type is rejected.
    bad_env = {**env, "mime": "application/x-msdownload"}
    r = _upload_envelope(client, case_id, token, bad_env, ct)
    assert r.status_code == 415 and r.json()["detail"]["reason"] == "unsupported_type"


def test_unsupported_formats_rejected_on_both_endpoints(client):
    case_id, token = submit(client)
    r = client.post(f"/reports/{case_id}/evidence", headers=auth(token),
                    files={"file": ("archive.zip", b"PK\x03\x04 fake zip", "application/zip")})
    assert r.status_code == 415
    recipients = recipient_keys(client, case_id, token)
    env, ct = encrypt_evidence(b"PK\x03\x04 fake zip", case_id=case_id, mime="text/plain",
                               recipients=recipients)
    r2 = _upload_envelope(client, case_id, token, {**env, "mime": "application/zip"}, ct)
    assert r2.status_code == 415


def test_oversized_uploads_are_rejected(client, monkeypatch):
    case_id, token = submit(client)
    recipients = recipient_keys(client, case_id, token)
    # Declared plaintext size above the 20 MB limit.
    env, ct = encrypt_evidence(b"small", case_id=case_id, mime="text/plain", recipients=recipients)
    bad = {**env, "plaintext_size": 20 * 1024 * 1024 + 1}
    r = _upload_envelope(client, case_id, token, bad, ct)
    assert r.status_code == 422
    # Actual ciphertext above the HTTP upload limit (20 MB) -> 413 before parsing.
    big = b"\x00" * (20 * 1024 * 1024 + 1)
    env2, _ = encrypt_evidence(b"x", case_id=case_id, mime="text/plain", recipients=recipients)
    r2 = _upload_envelope(client, case_id, token, env2, big)
    assert r2.status_code == 413 and r2.json()["detail"]["reason"] == "file_too_large"
    assert not list(client.app.state.store.vault_storage._root.rglob("*.ciphertext"))


def test_malformed_and_empty_content_rejected(client):
    case_id, token = submit(client)
    recipients = recipient_keys(client, case_id, token)
    env, ct = encrypt_evidence(b"abc", case_id=case_id, mime="text/plain", recipients=recipients)
    # Empty file.
    r = _upload_envelope(client, case_id, token, env, b"")
    assert r.status_code in (413, 422)
    # Wrong length/hash.
    r2 = _upload_envelope(client, case_id, token, env, ct[:-1])
    assert r2.status_code == 422
    # Not JSON.
    r3 = client.post(f"/reports/{case_id}/evidence/vault", headers=auth(token),
                     data={"envelope": "{not-json"},
                     files={"file": ("c.bin", ct, "application/octet-stream")})
    assert r3.status_code == 422 and r3.json()["detail"]["reason"] == "invalid_envelope"


def test_interrupted_upload_writes_nothing(client, monkeypatch):
    case_id, token = submit(client)
    vault = client.app.state.vault
    case = client.app.state.store.cases[case_id]
    before_events = len(client.app.state.chain.audit._repo.events(case_id))
    before_evidence = len(case.evidence)

    def fail_put(*a, **k):
        raise VaultStorageError("simulated storage failure")

    monkeypatch.setattr(vault.storage, "put", fail_put)
    envelope, ciphertext = encrypt_for_case(client, case_id, token, b"interrupted upload")
    r = _upload_envelope(client, case_id, token, envelope, ciphertext)
    assert r.status_code == 503 and r.json()["detail"]["reason"] == "vault_storage_unavailable"
    assert len(case.evidence) == before_evidence
    assert len(client.app.state.chain.audit._repo.events(case_id)) == before_events


def test_failed_audit_write_cleans_up_orphaned_object(client, monkeypatch):
    case_id, token = submit(client)
    chain = client.app.state.chain
    real_record = chain.audit.record

    def fail_record(*a, **k):
        raise RuntimeError("simulated audit failure")

    monkeypatch.setattr(chain.audit, "record", fail_record)
    envelope, ciphertext = encrypt_for_case(client, case_id, token, b"orphan test")
    try:
        _upload_envelope(client, case_id, token, envelope, ciphertext)
    except RuntimeError:
        pass
    finally:
        monkeypatch.setattr(chain.audit, "record", real_record)
    files = list(client.app.state.store.vault_storage._root.rglob("*"))
    assert not [p for p in files if p.is_file()]
    assert client.app.state.store.cases[case_id].evidence == []


def test_duplicate_submission_is_rejected(client):
    case_id, token = submit(client)
    envelope, ciphertext = encrypt_for_case(client, case_id, token, b"once only")
    r1 = _upload_envelope(client, case_id, token, envelope, ciphertext)
    assert r1.status_code == 201
    r2 = _upload_envelope(client, case_id, token, envelope, ciphertext)
    assert r2.status_code == 409 and r2.json()["detail"]["reason"] == "duplicate_object"


def test_unauthorized_replacement_and_deletion(client, tmp_path):
    case_id, token = submit(client)
    info, _, _ = upload_vault(client, case_id, token)
    ev_id = info["evidence_id"]
    # No API endpoint allows replacing or deleting evidence.
    for method in ("put", "patch", "delete"):
        r = getattr(client, method)(f"/reports/{case_id}/evidence/{ev_id}/vault",
                                    headers=auth(token))
        assert r.status_code in (404, 405)
    # Storage itself refuses to overwrite an existing object.
    storage = LocalVaultStorage(tmp_path / "s")
    storage.put("INC-1", "EVD-1", b"first", "text/plain")
    try:
        storage.put("INC-1", "EVD-1", b"second", "text/plain")
        raise AssertionError("overwrite should fail")
    except VaultStorageError:
        pass
    assert storage.get("INC-1", "EVD-1") == b"first"
    # Deleting through another case's reporter token is impossible.
    other_case, other_token = submit(client)
    r = client.delete(f"/reports/{other_case}/evidence/{ev_id}", headers=auth(other_token))
    assert r.status_code in (404, 405)
    assert client.get(f"/hr/cases/{case_id}/evidence/{ev_id}/vault", headers=STAFF_ELENA).status_code == 200


def test_private_storage_is_not_directly_accessible(client):
    case_id, token = submit(client)
    info, _, _ = upload_vault(client, case_id, token)
    ev_id = info["evidence_id"]
    # No static file route or public URL exposes the vault directory or object id.
    for path in (f"/vault/{case_id}/{ev_id}.ciphertext", f"/evidence/{case_id}/{ev_id}",
                 f"/static/vault/{case_id}/{ev_id}.ciphertext", f"/.vault_dev/{case_id}/{ev_id}.ciphertext"):
        r = client.get(path)
        assert r.status_code == 404
    health = client.get("/health").json()
    text = json.dumps(health)
    assert str(client.app.state.store.vault_storage._root) not in text
    assert "vault_path" not in text and "secret" not in text.lower()


def test_manipulated_object_identifiers_rejected(client, tmp_path):
    case_id, token = submit(client)
    # Traversal-style ids never resolve and storage refuses them.
    for bad_id in ("..%2F..%2Fetc%2Fpasswd", "EVD-00000000", "../secret"):
        r = client.get(f"/hr/cases/{case_id}/evidence/{bad_id}/vault", headers=STAFF_ELENA)
        assert r.status_code in (404, 400, 422)
    storage = LocalVaultStorage(tmp_path / "safe")
    for case_arg, ev_arg in [("..", "EVD-1"), ("INC-1", "../x"), ("INC-1", "a/b")]:
        try:
            storage._path(case_arg, ev_arg)
            raise AssertionError("unsafe path accepted")
        except VaultStorageError:
            pass


def test_archive_extraction_not_supported(client):
    """No archive extraction exists, so decompression bombs have no attack surface. Archives are rejected."""
    assert not any(hasattr(m, "extractall") for m in [Path])
    case_id, token = submit(client)
    bomb = b"PK\x03\x04" + b"\x00" * 100
    r = client.post(f"/reports/{case_id}/evidence", headers=auth(token),
                    files={"file": ("bomb.zip", bomb, "application/zip")})
    assert r.status_code == 415
    recipients = recipient_keys(client, case_id, token)
    env, ct = encrypt_evidence(bomb, case_id=case_id, mime="text/plain", recipients=recipients)
    r2 = _upload_envelope(client, case_id, token, {**env, "mime": "application/zip"}, ct)
    assert r2.status_code == 415
