"""Authenticated recipient public-key registry (remediation of key substitution).

The evidence API is not trusted to choose recipient keys. Every recipient public key is a record
signed by an independent registry authority (Ed25519). The authority private key stays outside the
application server's keyring and outside the repository; the server and the clients are provisioned
with the authority public key only. Clients (Flutter and, where supported, the browser) verify the
signature, recipient binding, key id, algorithm, key version, validity period and revocation status
before encrypting any evidence.

Canonical signed bytes (identical in Python, Dart and TypeScript):
  json.dumps({v, authority_key_id, recipient_id, key_id, key_version, algorithm, public_key,
              status, not_before, not_after, issued_at, rotated_from},
             sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
Signature: Ed25519 over those bytes, base64url (unpadded).
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey

from app.vault.envelope import RAW_KEY_BYTES, b64url, b64url_decode

CERT_VERSION = 1
ALGORITHM_X25519 = "X25519"
STATUS_ACTIVE = "active"
STATUS_REVOKED = "revoked"
_CERT_FIELDS = frozenset({
    "v", "authority_key_id", "recipient_id", "key_id", "key_version", "algorithm",
    "public_key", "status", "not_before", "not_after", "issued_at", "rotated_from",
})
SIGNED_FIELDS = _CERT_FIELDS
RECORD_FIELDS = _CERT_FIELDS | {"signature"}


class RegistryError(ValueError):
    """Registry record or authority key rejected. ``code`` is machine-readable."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _parse_time(value: Any, code: str = "invalid_validity") -> datetime:
    if not isinstance(value, str) or not value:
        raise RegistryError(code, "validity timestamp is required")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise RegistryError(code, "validity timestamp is not ISO-8601") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_now(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")


def canonical_certificate_bytes(record: dict[str, Any]) -> bytes:
    if not isinstance(record, dict):
        raise RegistryError("invalid_certificate", "certificate must be an object")
    if set(record) != SIGNED_FIELDS:
        raise RegistryError("invalid_certificate", "certificate has unexpected or missing fields")
    payload = {
        "v": record["v"], "authority_key_id": record["authority_key_id"],
        "recipient_id": record["recipient_id"], "key_id": record["key_id"],
        "key_version": record["key_version"], "algorithm": record["algorithm"],
        "public_key": record["public_key"], "status": record["status"],
        "not_before": record["not_before"], "not_after": record["not_after"],
        "issued_at": record["issued_at"], "rotated_from": record["rotated_from"],
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def make_certificate(*, authority: Ed25519PrivateKey, authority_key_id: str, recipient_id: str,
                     key_id: str, public_key_b64: str, key_version: int = 1,
                     status: str = STATUS_ACTIVE, not_before: str | None = None,
                     not_after: str | None = None, issued_at: str | None = None,
                     rotated_from: str = "") -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    nb = not_before or (now - timedelta(minutes=5)).isoformat(timespec="seconds")
    na = not_after or (now + timedelta(days=365)).isoformat(timespec="seconds")
    rec = {
        "v": CERT_VERSION, "authority_key_id": authority_key_id, "recipient_id": recipient_id,
        "key_id": key_id, "key_version": key_version, "algorithm": ALGORITHM_X25519,
        "public_key": public_key_b64, "status": status, "not_before": nb, "not_after": na,
        "issued_at": issued_at or iso_now(now), "rotated_from": rotated_from,
    }
    sig = authority.sign(canonical_certificate_bytes(rec))
    return {**rec, "signature": b64url(sig)}


def load_authority_public_key(pem_or_b64: str | None) -> Ed25519PublicKey:
    if not pem_or_b64 or not pem_or_b64.strip():
        raise RegistryError("authority_key_missing", "registry authority public key is not configured")
    raw = pem_or_b64.strip()
    try:
        if "BEGIN PUBLIC KEY" in raw:
            key = serialization.load_pem_public_key(raw.encode("utf-8"))
        else:
            der = b64url_decode(raw)
            key = serialization.load_der_public_key(der)
    except Exception:
        raise RegistryError("authority_key_invalid", "registry authority public key is invalid") from None
    if not isinstance(key, Ed25519PublicKey):
        raise RegistryError("authority_key_invalid", "registry authority key must be Ed25519")
    return key


def verify_certificate(record: Any, authority_public: Ed25519PublicKey, *,
                       expected_authority_key_id: str | None = None,
                       now: datetime | None = None, check_validity: bool = True,
                       allow_revoked: bool = False) -> dict[str, Any]:
    """Verify one signed recipient-key certificate. Raises RegistryError on any failure."""
    if not isinstance(record, dict) or set(record) != RECORD_FIELDS:
        raise RegistryError("invalid_certificate", "certificate has unexpected or missing fields")
    try:
        canonical_certificate_bytes({k: record[k] for k in SIGNED_FIELDS})
    except RegistryError:
        raise
    if record["v"] != CERT_VERSION:
        raise RegistryError("unsupported_certificate_version", "unsupported certificate version")
    if expected_authority_key_id is not None and record["authority_key_id"] != expected_authority_key_id:
        raise RegistryError("authority_mismatch", "certificate was issued by another authority")
    if record["algorithm"] != ALGORITHM_X25519:
        raise RegistryError("unsupported_key_algorithm", "recipient key algorithm is not X25519")
    if not isinstance(record["key_version"], int) or isinstance(record["key_version"], bool) \
            or record["key_version"] < 1:
        raise RegistryError("invalid_key_version", "key_version must be a positive integer")
    if record["status"] not in (STATUS_ACTIVE, STATUS_REVOKED):
        raise RegistryError("invalid_status", "unknown certificate status")
    try:
        raw_pub = b64url_decode(record["public_key"])
        if len(raw_pub) != RAW_KEY_BYTES:
            raise ValueError
        X25519PublicKey.from_public_bytes(raw_pub)
    except Exception:
        raise RegistryError("invalid_public_key", "recipient public key is not a 32-byte X25519 key") from None
    try:
        sig = b64url_decode(record["signature"])
    except Exception:
        raise RegistryError("invalid_signature_encoding", "signature is not valid base64url") from None
    try:
        authority_public.verify(sig, canonical_certificate_bytes({k: record[k] for k in SIGNED_FIELDS}))
    except InvalidSignature:
        raise RegistryError("invalid_signature", "certificate signature is not valid") from None
    not_before = _parse_time(record["not_before"])
    not_after = _parse_time(record["not_after"])
    if not_after <= not_before:
        raise RegistryError("invalid_validity", "certificate validity period is empty")
    if check_validity:
        check_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if check_now < not_before:
            raise RegistryError("not_yet_valid", "certificate is not valid yet")
        if check_now > not_after:
            raise RegistryError("certificate_expired", "certificate has expired")
        if record["status"] == STATUS_REVOKED and not allow_revoked:
            raise RegistryError("certificate_revoked", "recipient key has been revoked")
    if not isinstance(record["recipient_id"], str) or not record["recipient_id"]:
        raise RegistryError("invalid_certificate", "recipient_id is required")
    if not isinstance(record["key_id"], str) or not record["key_id"]:
        raise RegistryError("invalid_certificate", "key_id is required")
    return record


def sign_rotation_chain(records: list[dict], authority_public: Ed25519PublicKey, *,
                        now: datetime | None = None) -> dict[str, dict]:
    """Verify every certificate and return the currently valid key per recipient.

    Rejects an unauthenticated replacement: a higher key_version must name the previous key id in
    ``rotated_from``. Duplicate versions with different keys are rejected. Revoked or expired
    latest records are excluded from the active map.
    """
    by_recipient: dict[str, list[dict]] = {}
    for rec in records:
        # Signature and structure are always checked; validity is checked per record below.
        verified = verify_certificate(rec, authority_public, now=now, check_validity=False)
        by_recipient.setdefault(verified["recipient_id"], []).append(verified)
    active: dict[str, dict] = {}
    check_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    for rid, items in by_recipient.items():
        items_sorted = sorted(items, key=lambda r: r["key_version"])
        seen_versions: dict[int, str] = {}
        prev_key = ""
        for item in items_sorted:
            if item["key_version"] in seen_versions:
                raise RegistryError("duplicate_key_version", f"duplicate key version for {rid}")
            seen_versions[item["key_version"]] = item["key_id"]
            if item["key_version"] > 1:
                if not item["rotated_from"] or item["rotated_from"] != prev_key:
                    raise RegistryError("unauthenticated_key_replacement",
                                        f"key v{item['key_version']} for {rid} is not a valid rotation")
            elif item["rotated_from"]:
                raise RegistryError("invalid_rotation", "initial key must not name a previous key")
            prev_key = item["key_id"]
        latest = items_sorted[-1]
        if latest["status"] == STATUS_REVOKED:
            continue
        nb = _parse_time(latest["not_before"])
        na = _parse_time(latest["not_after"])
        if check_now < nb or check_now > na:
            continue
        active[rid] = latest
    return active


@dataclass(frozen=True)
class RegistryFile:
    authority_key_id: str
    records: list[dict]
    audit_keys: dict
    authority_public_pem: str | None = None


def load_registry_file(path: str | Path, authority_public: Ed25519PublicKey) -> RegistryFile:
    p = Path(path)
    if not p.exists():
        raise RegistryError("registry_not_found", "signed recipient registry file not found")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        raise RegistryError("registry_invalid", "signed recipient registry is not valid JSON") from None
    if not isinstance(data, dict):
        raise RegistryError("registry_invalid", "registry must be a JSON object")
    authority_key_id = data.get("authority_key_id")
    records = data.get("records")
    if not isinstance(authority_key_id, str) or not authority_key_id:
        raise RegistryError("registry_invalid", "registry needs authority_key_id")
    if not isinstance(records, list) or not records:
        raise RegistryError("registry_invalid", "registry needs a non-empty signed records list")
    for rec in records:
        if not isinstance(rec, dict) or rec.get("authority_key_id") != authority_key_id:
            raise RegistryError("authority_mismatch", "registry record authority does not match registry")
        verify_certificate(rec, authority_public, expected_authority_key_id=authority_key_id,
                           check_validity=False)
    audit_keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}
    return RegistryFile(authority_key_id, records, audit_keys)
