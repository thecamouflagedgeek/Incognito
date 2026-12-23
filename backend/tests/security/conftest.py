"""Shared fixtures for the Phase 07 security regression suite.

All keys, identities, cases and evidence are synthetic and created under pytest's tmp_path.
Nothing here contacts a database, storage service, blockchain RPC or live system.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from app.chain.signals import complaint_scope_text
from app.stub.main import create_app
from app.vault.envelope import encrypt_evidence
from app.vault.key_registry import make_certificate, verify_certificate
from app.vault.keys import generate_recipient_keypair
from app.vault.key_registry import load_authority_public_key
from tests.stub.test_stub_api import proof

ADMIN = {"X-Stub-Admin": "adm"}
STAFF_ELENA = {"X-Stub-Admin": "adm", "X-Staff-Id": "usr_elena"}
STAFF_SARAH = {"X-Stub-Admin": "adm", "X-Staff-Id": "usr_sarah"}
STAFF_PRIYA = {"X-Stub-Admin": "adm", "X-Staff-Id": "usr_priya"}
STAFF_MARCUS = {"X-Stub-Admin": "adm", "X-Staff-Id": "usr_marcus"}
AUDIT_KEY_ID = "audit-test-1"
AUTHORITY_KEY_ID = "registry-authority-test-1"


class KeyMaterial:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.private = {}
        self.public = {}
        now = datetime.now(timezone.utc)
        self.not_before = (now - timedelta(minutes=5)).isoformat(timespec="seconds")
        self.not_after = (now + timedelta(days=30)).isoformat(timespec="seconds")
        self.authority = Ed25519PrivateKey.generate()
        authority_private_pem = self.authority.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption())
        (tmp_path / "registry_authority_signing_key.pem").write_bytes(authority_private_pem)
        self.authority_public_pem = self.authority.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
        self.authority_public_path = tmp_path / "registry_authority_public_key.pem"
        self.authority_public_path.write_text(self.authority_public_pem, encoding="utf-8")
        self.records = []
        self.recipient_records = {}
        for staff, role in [("usr_elena", "assigned_investigator"), ("usr_sarah", "hr_reviewer"),
                            ("usr_marcus", "committee_member")]:
            priv, pub = generate_recipient_keypair()
            self.private[staff] = priv
            self.public[staff] = pub
            rec = make_certificate(
                authority=self.authority, authority_key_id=AUTHORITY_KEY_ID,
                recipient_id=staff, key_id=f"recipient-{staff}-1", public_key_b64=pub,
                key_version=1, not_before=self.not_before, not_after=self.not_after)
            self.records.append(rec)
            self.recipient_records[staff] = rec
        audit_key = Ed25519PrivateKey.generate()
        (tmp_path / "audit_signing_key.pem").write_bytes(audit_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        audit_public = audit_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
        self.trusted = {AUDIT_KEY_ID: {"public_key_pem": audit_public, "algorithm": "Ed25519", "status": "active"}}
        self.keyring_path = tmp_path / "vault_public_keys.json"
        self.write_registry(self.records)
        self.signing_key_path = tmp_path / "audit_signing_key.pem"
        self.vault_dir = tmp_path / "vault"
        self.key_audit_log = tmp_path / "vault_key_audit.jsonl"

    def write_registry(self, records, authority_key_id=AUTHORITY_KEY_ID):
        self.records = list(records)
        self.keyring_path.write_text(json.dumps({
            "authority_key_id": authority_key_id, "records": list(records), "keys": self.trusted,
        }), encoding="utf-8")

    def sign(self, recipient_id, key_id, public_key, *, key_version=1, status="active",
             rotated_from="", not_before=None, not_after=None) -> dict:
        return make_certificate(
            authority=self.authority, authority_key_id=AUTHORITY_KEY_ID, recipient_id=recipient_id,
            key_id=key_id, public_key_b64=public_key, key_version=key_version, status=status,
            rotated_from=rotated_from, not_before=not_before or self.not_before,
            not_after=not_after or self.not_after)


@pytest.fixture
def keys(tmp_path):
    return KeyMaterial(tmp_path)


def make_env(tmp_path, keys: KeyMaterial, **overrides):
    env = {
        "CHAIN_MODE": "offline", "DEMO_MODE": "false", "STUB_ADMIN_KEY": "adm",
        "STUB_ENROLL_CODES": "CODE-1", "ANCHOR_INTERVAL_S": "0.05",
        "VAULT_STORAGE_DIR": str(keys.vault_dir),
        "VAULT_KEYRING_PATH": str(keys.keyring_path),
        "VAULT_REGISTRY_AUTHORITY_KEY_PATH": str(keys.authority_public_path),
        "VAULT_KEY_AUDIT_LOG_PATH": str(keys.key_audit_log),
        "AUDIT_SIGNING_KEY_PATH": str(keys.signing_key_path),
        "AUDIT_SIGNING_KEY_ID": AUDIT_KEY_ID,
        "AUDIT_TRUSTED_KEYS_PATH": str(keys.keyring_path),
        "ENCRYPTION_KEY": "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
        "STUB_STATE_PATH": str(tmp_path / "stub_state.json"),
    }
    env.update(overrides)
    return env


@pytest.fixture
def client(tmp_path, keys):
    app = create_app(make_env(tmp_path, keys))
    app.state.test_keys = keys
    with TestClient(app) as c:
        yield c


_counter = iter(range(1, 100_000))


def fresh_payload(**over):
    n = next(_counter)
    p = {"category": "Bullying", "categories": ["Bullying"], "title": f"Case {n}",
         "description": f"Synthetic security test description {n}.", "incident_date": "2026-10-09",
         "client_nonce": f"nonce-{n:010d}"}
    p.update(over)
    return json.dumps(p, separators=(",", ":"))


def submit(client, payload=None):
    payload = payload or fresh_payload()
    scope = complaint_scope_text(datetime.now(timezone.utc).date())
    r = client.post("/reports", json={"payload": payload, "proof": proof(payload, scope)})
    assert r.status_code == 201, r.text
    return r.json()["case_id"], r.json()["case_token"]


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def verify_recipients(recipients: list[dict], authorities: dict[str, str] | None = None) -> list[tuple]:
    """Reference client verifier: check every signed certificate before encrypting."""
    out = []
    for item in recipients:
        cert = item.get("certificate")
        authority_pem = (authorities or {}).get(cert.get("authority_key_id") if isinstance(cert, dict) else "")
        if authority_pem is None:
            raise AssertionError("unknown registry authority")
        authority = load_authority_public_key(authority_pem)
        verified = verify_certificate(cert, authority,
                                      expected_authority_key_id=cert.get("authority_key_id"))
        if (verified["recipient_id"] != item.get("recipient_id")
                or verified["key_id"] != item.get("key_id")
                or verified["public_key"] != item.get("public_key")):
            raise AssertionError("response fields do not match signed certificate")
        out.append((verified["recipient_id"], verified["key_id"], verified["public_key"],
                    int(verified["key_version"]), verified))
    return out


def recipient_keys(client, case_id, token):
    r = client.get(f"/reports/{case_id}/vault-recipient-keys", headers=auth(token))
    assert r.status_code == 200, r.text
    return [(k["recipient_id"], k["key_id"], k["public_key"], int(k.get("key_version", 1)))
            for k in r.json()["recipients"]]


def encrypt_for_case(client, case_id, token, plaintext: bytes, mime="text/plain", name="evidence.txt",
                     **over):
    recipients = recipient_keys(client, case_id, token)
    envelope, ciphertext = encrypt_evidence(plaintext, case_id=case_id, mime=mime, recipients=recipients,
                                            display_name=name, **over)
    return envelope, ciphertext


def upload_vault(client, case_id, token, plaintext=None, mime="text/plain", name="evidence.txt", **over):
    plaintext = plaintext or f"synthetic evidence {next(_counter)}".encode()
    envelope, ciphertext = encrypt_for_case(client, case_id, token, plaintext, mime, name, **over)
    r = client.post(f"/reports/{case_id}/evidence/vault", headers=auth(token),
                    data={"envelope": json.dumps(envelope)},
                    files={"file": ("ciphertext.bin", ciphertext, "application/octet-stream")})
    assert r.status_code == 201, r.text
    return r.json(), envelope, ciphertext
