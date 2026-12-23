"""Versioned encrypted-evidence envelope format (client-side AES-256-GCM + X25519 key wrapping).

Format v2 (``incognito.evidence.vault``, current):
  * Fresh 256-bit DEK and fresh 96-bit nonce per evidence object.
  * AES-256-GCM with associated data (AAD) that binds: version, algorithm, case id, evidence id,
    object id, MIME type, plaintext size, top-level DEK key id, sanitized display name and a
    keyed plaintext commitment.
  * No unsalted plaintext SHA-256 is exposed. Instead ``plaintext_commitment`` is
    HMAC-SHA256(key = HKDF-SHA256(DEK, info="incognito-vault-v2:plaintext-commit"), plaintext),
    so an observer without the DEK cannot test candidate plaintexts.
  * Each recipient grant carries the recipient key id and key version, and the key-wrap AAD binds
    recipient id, key id, key version, ephemeral key, case id and evidence id.
  * Clients must pass the expected case id and evidence id from the request context before
    decrypting; a mismatched envelope is rejected.

Format v1 is read-only legacy (previously stored evidence): it carries the old AAD and the
unsalted ``plaintext_sha256``. New uploads must use v2 (server rejects v1 unless a migration flag
is explicitly enabled). Decryption supports v1 only for reading old records.

Canonical AAD v2:
  incognito-vault-v2|AES-256-GCM|case=..|evidence=..|object=..|mime=..|size=..|key_id=..|display_name=..|commitment=..
Key-wrap AAD v2:
  incognito-vault-v2|keywrap|{recipient_id}|{key_id}|{key_version}|{ephemeral}|case={case_id}|evidence={evidence_id}
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

VAULT_FORMAT = "incognito.evidence.vault"
VAULT_VERSION = 2
LEGACY_VERSION = 1
ALGORITHM = "AES-256-GCM"
KEY_WRAP_SCHEME = "X25519-HKDF-SHA256-AES-256-GCM"
KW_INFO = b"incognito-vault-v1:keywrap"
KW_INFO_V2 = b"incognito-vault-v2:keywrap"
PLAINTEXT_COMMIT_INFO = b"incognito-vault-v2:plaintext-commit"
NONCE_BYTES = 12
TAG_BYTES = 16
RAW_KEY_BYTES = 32
MAX_CIPHERTEXT_BYTES = 10 * 1024 * 1024
MAX_PLAINTEXT_BYTES = 20 * 1024 * 1024
MAX_KEY_GRANTS = 32
SUPPORTED_MIMES = frozenset({"image/jpeg", "image/png", "application/pdf", "text/plain"})
_OBJECT_ID = re.compile(r"^[a-f0-9]{32}$")
_KEY_ID = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")
_EVIDENCE_ID = re.compile(r"^EVD-[A-Za-z0-9]{4,32}$")

ENVELOPE_FIELDS_V1 = frozenset({
    "format", "version", "algorithm", "object_id", "case_id", "mime", "plaintext_size",
    "plaintext_sha256", "nonce", "key_id", "key_grants", "ciphertext_sha256",
    "ciphertext_length", "display_name",
})
GRANT_FIELDS_V1 = frozenset({"recipient_id", "key_id", "scheme", "ephemeral_public_key", "nonce", "wrapped_key"})
ENVELOPE_FIELDS = frozenset({
    "format", "version", "algorithm", "object_id", "case_id", "evidence_id", "mime", "plaintext_size",
    "plaintext_commitment", "nonce", "key_id", "key_grants", "ciphertext_sha256",
    "ciphertext_length", "display_name",
})
GRANT_FIELDS = frozenset({"recipient_id", "key_id", "key_version", "scheme", "ephemeral_public_key",
                          "nonce", "wrapped_key"})


class EnvelopeError(ValueError):
    """Envelope rejected. ``code`` is a stable machine-readable reason."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64url_decode(value: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise ValueError("empty base64 value")
    padded = value + "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def canonical_aad(case_id: str, object_id: str, mime: str, plaintext_size: int,
                  plaintext_sha256: str, version: int = LEGACY_VERSION,
                  algorithm: str = ALGORITHM) -> bytes:
    """Legacy v1 AAD (used only to read previously stored evidence)."""
    return (f"incognito-vault-v{version}|{algorithm}|case={case_id}|object={object_id}"
            f"|mime={mime}|size={plaintext_size}|plaintext_sha256={plaintext_sha256}").encode("utf-8")


def keywrap_aad(recipient_id: str, key_id: str, ephemeral_public_key: str) -> bytes:
    """Legacy v1 key-wrap AAD."""
    return f"incognito-vault-v{LEGACY_VERSION}|keywrap|{recipient_id}|{key_id}|{ephemeral_public_key}".encode("utf-8")


def canonical_aad_v2(*, case_id: str, evidence_id: str, object_id: str, mime: str, plaintext_size: int,
                     key_id: str, display_name: str, plaintext_commitment: str,
                     version: int = VAULT_VERSION, algorithm: str = ALGORITHM) -> bytes:
    return (f"incognito-vault-v{version}|{algorithm}|case={case_id}|evidence={evidence_id}"
            f"|object={object_id}|mime={mime}|size={plaintext_size}|key_id={key_id}"
            f"|display_name={display_name}|commitment={plaintext_commitment}").encode("utf-8")


def keywrap_aad_v2(*, recipient_id: str, key_id: str, key_version: int, ephemeral_public_key: str,
                   case_id: str, evidence_id: str) -> bytes:
    return (f"incognito-vault-v{VAULT_VERSION}|keywrap|{recipient_id}|{key_id}|{key_version}"
            f"|{ephemeral_public_key}|case={case_id}|evidence={evidence_id}").encode("utf-8")


def _plaintext_commitment_key(dek: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=PLAINTEXT_COMMIT_INFO).derive(dek)


def compute_plaintext_commitment(dek: bytes, plaintext: bytes) -> str:
    return hmac.new(_plaintext_commitment_key(dek), plaintext, hashlib.sha256).hexdigest()


def _safe_display_name(name: Any) -> str:
    if name is None:
        return "evidence"
    if not isinstance(name, str):
        raise EnvelopeError("invalid_envelope", "display_name must be a string")
    base = name.replace("\\", "/").split("/")[-1]
    base = "".join(ch for ch in base if ch.isprintable() and ch not in '<>:"|?*').strip()
    if not base or base in (".", "..") or ".." in base or not base.strip("."):
        return "evidence"
    return base[:120]


@dataclass(frozen=True)
class ValidatedEnvelope:
    envelope: dict[str, Any]
    object_id: str
    mime: str
    plaintext_size: int
    ciphertext_sha256: str
    nonce: bytes
    key_id: str
    recipients: tuple[str, ...]
    display_name: str
    version: int
    evidence_id: str = ""
    plaintext_commitment: str = ""


def _validate_common(envelope: dict, ciphertext: bytes, case_id: str):
    if envelope["format"] != VAULT_FORMAT:
        raise EnvelopeError("unsupported_format", "unknown encryption format")
    if envelope["algorithm"] != ALGORITHM:
        raise EnvelopeError("unsupported_algorithm", "unsupported encryption algorithm")
    if envelope["case_id"] != case_id:
        raise EnvelopeError("case_mismatch", "envelope case does not match the request case")
    object_id = envelope["object_id"]
    if not isinstance(object_id, str) or not _OBJECT_ID.match(object_id):
        raise EnvelopeError("invalid_envelope", "object_id must be 32 lowercase hex characters")
    mime = envelope["mime"]
    if mime not in SUPPORTED_MIMES:
        raise EnvelopeError("unsupported_type", "evidence type is not supported by the vault")
    size = envelope["plaintext_size"]
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0 or size > MAX_PLAINTEXT_BYTES:
        raise EnvelopeError("invalid_envelope", "plaintext_size is out of range")
    if len(ciphertext) == 0 or len(ciphertext) > MAX_CIPHERTEXT_BYTES:
        raise EnvelopeError("file_too_large", "ciphertext is empty or exceeds the size limit")
    if envelope["ciphertext_length"] != len(ciphertext):
        raise EnvelopeError("ciphertext_length_mismatch", "ciphertext length does not match envelope")
    digest = hashlib.sha256(ciphertext).hexdigest()
    if not isinstance(envelope["ciphertext_sha256"], str) or envelope["ciphertext_sha256"] != digest:
        raise EnvelopeError("ciphertext_hash_mismatch", "ciphertext does not match envelope fingerprint")
    try:
        nonce = b64url_decode(envelope["nonce"])
    except Exception:
        raise EnvelopeError("invalid_envelope", "nonce is not valid base64") from None
    if len(nonce) != NONCE_BYTES:
        raise EnvelopeError("invalid_nonce", "AES-GCM nonce must be 96 bits")
    key_id = envelope["key_id"]
    if not isinstance(key_id, str) or not _KEY_ID.match(key_id):
        raise EnvelopeError("invalid_envelope", "invalid key_id")
    return object_id, mime, size, digest, nonce, key_id


def _validate_v1(envelope: dict, *, case_id: str, ciphertext: bytes) -> ValidatedEnvelope:
    if envelope["version"] != LEGACY_VERSION or isinstance(envelope["version"], bool):
        raise EnvelopeError("unsupported_version", f"unsupported encryption version {envelope['version']!r}")
    object_id, mime, size, digest, nonce, key_id = _validate_common(envelope, ciphertext, case_id)
    plain_sha = envelope["plaintext_sha256"]
    if not isinstance(plain_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", plain_sha):
        raise EnvelopeError("invalid_envelope", "plaintext_sha256 must be 64 lowercase hex characters")
    grants = envelope["key_grants"]
    if not isinstance(grants, list) or not grants or len(grants) > MAX_KEY_GRANTS:
        raise EnvelopeError("missing_key_envelope", "at least one recipient key grant is required")
    recipients: list[str] = []
    for grant in grants:
        if not isinstance(grant, dict) or set(grant) != GRANT_FIELDS_V1:
            raise EnvelopeError("invalid_envelope", "malformed key grant")
        if not isinstance(grant["recipient_id"], str) or len(grant["recipient_id"]) > 80:
            raise EnvelopeError("invalid_envelope", "invalid recipient_id")
        if not isinstance(grant["key_id"], str) or not _KEY_ID.match(grant["key_id"]):
            raise EnvelopeError("invalid_envelope", "invalid grant key_id")
        if grant["scheme"] != KEY_WRAP_SCHEME:
            raise EnvelopeError("unsupported_key_wrap", "unsupported key wrapping scheme")
        try:
            ephemeral = b64url_decode(grant["ephemeral_public_key"])
            grant_nonce = b64url_decode(grant["nonce"])
            wrapped = b64url_decode(grant["wrapped_key"])
        except Exception:
            raise EnvelopeError("invalid_envelope", "key grant has invalid base64 fields") from None
        if len(ephemeral) != RAW_KEY_BYTES:
            raise EnvelopeError("invalid_envelope", "ephemeral public key must be 32 bytes")
        if len(grant_nonce) != NONCE_BYTES:
            raise EnvelopeError("invalid_envelope", "key-wrap nonce must be 96 bits")
        if len(wrapped) != RAW_KEY_BYTES + TAG_BYTES:
            raise EnvelopeError("invalid_envelope", "wrapped key has an invalid length")
        if grant["recipient_id"] in recipients:
            raise EnvelopeError("invalid_envelope", "duplicate recipient key grant")
        recipients.append(grant["recipient_id"])
    display_name = _safe_display_name(envelope.get("display_name"))
    normalized = {**envelope, "display_name": display_name}
    return ValidatedEnvelope(normalized, object_id, mime, size, digest, nonce, key_id,
                             tuple(recipients), display_name, LEGACY_VERSION)


def _validate_v2(envelope: dict, *, case_id: str, ciphertext: bytes) -> ValidatedEnvelope:
    if envelope["version"] != VAULT_VERSION or isinstance(envelope["version"], bool):
        raise EnvelopeError("unsupported_version", f"unsupported encryption version {envelope['version']!r}")
    object_id, mime, size, digest, nonce, key_id = _validate_common(envelope, ciphertext, case_id)
    evidence_id = envelope["evidence_id"]
    if not isinstance(evidence_id, str) or not _EVIDENCE_ID.match(evidence_id):
        raise EnvelopeError("invalid_envelope", "evidence_id must match EVD-<alphanumeric>")
    commitment = envelope["plaintext_commitment"]
    if not isinstance(commitment, str) or not re.fullmatch(r"[0-9a-f]{64}", commitment):
        raise EnvelopeError("invalid_envelope", "plaintext_commitment must be 64 lowercase hex characters")
    grants = envelope["key_grants"]
    if not isinstance(grants, list) or not grants or len(grants) > MAX_KEY_GRANTS:
        raise EnvelopeError("missing_key_envelope", "at least one recipient key grant is required")
    recipients: list[str] = []
    for grant in grants:
        if not isinstance(grant, dict) or set(grant) != GRANT_FIELDS:
            raise EnvelopeError("invalid_envelope", "malformed key grant")
        if not isinstance(grant["recipient_id"], str) or len(grant["recipient_id"]) > 80:
            raise EnvelopeError("invalid_envelope", "invalid recipient_id")
        if not isinstance(grant["key_id"], str) or not _KEY_ID.match(grant["key_id"]):
            raise EnvelopeError("invalid_envelope", "invalid grant key_id")
        if not isinstance(grant["key_version"], int) or isinstance(grant["key_version"], bool) \
                or grant["key_version"] < 1:
            raise EnvelopeError("invalid_envelope", "invalid grant key_version")
        if grant["scheme"] != KEY_WRAP_SCHEME:
            raise EnvelopeError("unsupported_key_wrap", "unsupported key wrapping scheme")
        try:
            ephemeral = b64url_decode(grant["ephemeral_public_key"])
            grant_nonce = b64url_decode(grant["nonce"])
            wrapped = b64url_decode(grant["wrapped_key"])
        except Exception:
            raise EnvelopeError("invalid_envelope", "key grant has invalid base64 fields") from None
        if len(ephemeral) != RAW_KEY_BYTES:
            raise EnvelopeError("invalid_envelope", "ephemeral public key must be 32 bytes")
        if len(grant_nonce) != NONCE_BYTES:
            raise EnvelopeError("invalid_envelope", "key-wrap nonce must be 96 bits")
        if len(wrapped) != RAW_KEY_BYTES + TAG_BYTES:
            raise EnvelopeError("invalid_envelope", "wrapped key has an invalid length")
        if grant["recipient_id"] in recipients:
            raise EnvelopeError("invalid_envelope", "duplicate recipient key grant")
        recipients.append(grant["recipient_id"])
    display_name = _safe_display_name(envelope.get("display_name"))
    normalized = {**envelope, "display_name": display_name}
    return ValidatedEnvelope(normalized, object_id, mime, size, digest, nonce, key_id,
                             tuple(recipients), display_name, VAULT_VERSION, evidence_id, commitment)


def validate_envelope(envelope: Any, *, case_id: str, ciphertext: bytes,
                      allow_legacy: bool = True) -> ValidatedEnvelope:
    """Strictly validate an envelope against the case and the exact ciphertext bytes received."""
    if not isinstance(envelope, dict):
        raise EnvelopeError("invalid_envelope", "envelope must be a JSON object")
    version = envelope.get("version")
    fields = ENVELOPE_FIELDS_V1 if version == LEGACY_VERSION else ENVELOPE_FIELDS
    unknown = set(envelope) - fields
    if unknown:
        raise EnvelopeError("invalid_envelope", f"unexpected envelope field(s): {sorted(unknown)}")
    missing = fields - {"display_name"} - set(envelope)
    if missing:
        raise EnvelopeError("invalid_envelope", f"missing envelope field(s): {sorted(missing)}")
    if version == LEGACY_VERSION:
        if not allow_legacy:
            raise EnvelopeError("unsupported_version",
                                "encryption version 1 is legacy read-only; new evidence must use version 2")
        return _validate_v1(envelope, case_id=case_id, ciphertext=ciphertext)
    if version == VAULT_VERSION:
        return _validate_v2(envelope, case_id=case_id, ciphertext=ciphertext)
    raise EnvelopeError("unsupported_version", f"unsupported encryption version {version!r}")


def new_object_id() -> str:
    return os.urandom(16).hex()


def new_key_id() -> str:
    return "dek-" + os.urandom(8).hex()


def new_evidence_id() -> str:
    return "EVD-" + os.urandom(4).hex().upper()


def _wrap_dek(dek: bytes, *, recipient_id: str, recipient_key_id: str, recipient_key_version: int,
              recipient_public_b64: str, case_id: str, evidence_id: str) -> dict:
    """X25519 ECDH (ephemeral sender key) -> HKDF-SHA256 -> AES-256-GCM wrap of the DEK (v2)."""
    try:
        recipient_raw = b64url_decode(recipient_public_b64)
        if len(recipient_raw) != RAW_KEY_BYTES:
            raise ValueError
        recipient_pub = X25519PublicKey.from_public_bytes(recipient_raw)
    except Exception:
        raise EnvelopeError("invalid_recipient_key", "recipient X25519 public key is invalid") from None
    ephemeral_priv = X25519PrivateKey.generate()
    ephemeral_pub_b64 = b64url(ephemeral_priv.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw))
    shared = ephemeral_priv.exchange(recipient_pub)
    kek = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=KW_INFO_V2).derive(shared)
    nonce = os.urandom(NONCE_BYTES)
    aad = keywrap_aad_v2(recipient_id=recipient_id, key_id=recipient_key_id,
                         key_version=recipient_key_version, ephemeral_public_key=ephemeral_pub_b64,
                         case_id=case_id, evidence_id=evidence_id)
    wrapped = AESGCM(kek).encrypt(nonce, dek, aad)
    return {"recipient_id": recipient_id, "key_id": recipient_key_id,
            "key_version": recipient_key_version, "scheme": KEY_WRAP_SCHEME,
            "ephemeral_public_key": ephemeral_pub_b64, "nonce": b64url(nonce),
            "wrapped_key": b64url(wrapped)}


def encrypt_evidence(plaintext: bytes, *, case_id: str, mime: str,
                     recipients: list[tuple], object_id: str | None = None,
                     display_name: str | None = None, evidence_id: str | None = None,
                     version: int = VAULT_VERSION) -> tuple[dict, bytes]:
    """Reference client-side encryption (used by tests; Dart and browsers perform the same steps).

    ``recipients``: list of (recipient_id, key_id, public_key_b64url[, key_version]).
    ``version`` may be 1 only to generate legacy fixtures; new evidence uses version 2.
    """
    if version != VAULT_VERSION:
        if version != LEGACY_VERSION:
            raise EnvelopeError("unsupported_version", "unsupported encryption version")
        return _encrypt_evidence_v1(plaintext, case_id=case_id, mime=mime, recipients=recipients,
                                    object_id=object_id, display_name=display_name)
    if mime not in SUPPORTED_MIMES:
        raise EnvelopeError("unsupported_type", "unsupported evidence mime type")
    if not plaintext or len(plaintext) > MAX_PLAINTEXT_BYTES:
        raise EnvelopeError("file_too_large", "plaintext is empty or too large")
    if not recipients:
        raise EnvelopeError("recipient_keys_unavailable", "no recipient public keys are available")
    object_id = object_id or new_object_id()
    evidence_id = evidence_id or new_evidence_id()
    if not _EVIDENCE_ID.match(evidence_id):
        raise EnvelopeError("invalid_envelope", "invalid evidence_id")
    key_id = new_key_id()
    display = _safe_display_name(display_name)
    nonce = os.urandom(NONCE_BYTES)
    dek = os.urandom(32)
    commitment = compute_plaintext_commitment(dek, plaintext)
    aad = canonical_aad_v2(case_id=case_id, evidence_id=evidence_id, object_id=object_id, mime=mime,
                           plaintext_size=len(plaintext), key_id=key_id, display_name=display,
                           plaintext_commitment=commitment)
    try:
        ciphertext = AESGCM(dek).encrypt(nonce, plaintext, aad)
        grants = []
        for item in recipients:
            if len(item) == 4:
                rid, rid_key_id, pub, key_version = item
            else:
                rid, rid_key_id, pub = item
                key_version = 1
            grants.append(_wrap_dek(dek, recipient_id=rid, recipient_key_id=rid_key_id,
                                    recipient_key_version=int(key_version),
                                    recipient_public_b64=pub, case_id=case_id,
                                    evidence_id=evidence_id))
    finally:
        del dek
    envelope = {
        "format": VAULT_FORMAT, "version": VAULT_VERSION, "algorithm": ALGORITHM,
        "object_id": object_id, "case_id": case_id, "evidence_id": evidence_id, "mime": mime,
        "plaintext_size": len(plaintext), "plaintext_commitment": commitment,
        "nonce": b64url(nonce), "key_id": key_id, "key_grants": grants,
        "ciphertext_sha256": hashlib.sha256(ciphertext).hexdigest(),
        "ciphertext_length": len(ciphertext), "display_name": display,
    }
    return envelope, ciphertext


def _encrypt_evidence_v1(plaintext: bytes, *, case_id: str, mime: str, recipients: list[tuple],
                         object_id: str | None = None, display_name: str | None = None) -> tuple[dict, bytes]:
    if mime not in SUPPORTED_MIMES:
        raise EnvelopeError("unsupported_type", "unsupported evidence mime type")
    if not plaintext or len(plaintext) > MAX_PLAINTEXT_BYTES:
        raise EnvelopeError("file_too_large", "plaintext is empty or too large")
    if not recipients:
        raise EnvelopeError("recipient_keys_unavailable", "no recipient public keys are available")
    object_id = object_id or new_object_id()
    key_id = new_key_id()
    plaintext_sha256 = hashlib.sha256(plaintext).hexdigest()
    nonce = os.urandom(NONCE_BYTES)
    aad = canonical_aad(case_id, object_id, mime, len(plaintext), plaintext_sha256)
    dek = os.urandom(32)
    try:
        ciphertext = AESGCM(dek).encrypt(nonce, plaintext, aad)
        grants = []
        for item in recipients:
            rid, rid_key_id, pub = item[0], item[1], item[2]
            try:
                recipient_raw = b64url_decode(pub)
                if len(recipient_raw) != RAW_KEY_BYTES:
                    raise ValueError
                recipient_pub = X25519PublicKey.from_public_bytes(recipient_raw)
            except Exception:
                raise EnvelopeError("invalid_recipient_key", "recipient X25519 public key is invalid") from None
            ephemeral_priv = X25519PrivateKey.generate()
            ephemeral_pub_b64 = b64url(ephemeral_priv.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw))
            shared = ephemeral_priv.exchange(recipient_pub)
            kek = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=KW_INFO).derive(shared)
            wrap_nonce = os.urandom(NONCE_BYTES)
            wrap_aad = keywrap_aad(rid, rid_key_id, ephemeral_pub_b64)
            wrapped = AESGCM(kek).encrypt(wrap_nonce, dek, wrap_aad)
            grants.append({"recipient_id": rid, "key_id": rid_key_id, "scheme": KEY_WRAP_SCHEME,
                           "ephemeral_public_key": ephemeral_pub_b64, "nonce": b64url(wrap_nonce),
                           "wrapped_key": b64url(wrapped)})
    finally:
        del dek
    envelope = {
        "format": VAULT_FORMAT, "version": LEGACY_VERSION, "algorithm": ALGORITHM,
        "object_id": object_id, "case_id": case_id, "mime": mime, "plaintext_size": len(plaintext),
        "plaintext_sha256": plaintext_sha256, "nonce": b64url(nonce), "key_id": key_id,
        "key_grants": grants, "ciphertext_sha256": hashlib.sha256(ciphertext).hexdigest(),
        "ciphertext_length": len(ciphertext), "display_name": _safe_display_name(display_name),
    }
    return envelope, ciphertext


def decrypt_evidence(envelope: dict, ciphertext: bytes, *, private_key_b64: str, recipient_id: str,
                     expected_case_id: str | None = None,
                     expected_evidence_id: str | None = None) -> bytes:
    """Recipient-side decrypt. Requires expected case id and evidence id for v2 envelopes.
    Any changed byte, nonce, tag, key id, recipient or AAD fails."""
    if not isinstance(envelope, dict):
        raise EnvelopeError("invalid_envelope", "envelope must be a JSON object")
    version = envelope.get("version")
    if version == VAULT_VERSION:
        if not expected_case_id or not expected_evidence_id:
            raise EnvelopeError("context_required",
                                "expected case id and evidence id are required for decryption")
        if envelope.get("case_id") != expected_case_id:
            raise EnvelopeError("case_mismatch", "envelope case does not match the expected case")
        if envelope.get("evidence_id") != expected_evidence_id:
            raise EnvelopeError("evidence_mismatch", "envelope evidence does not match the expected record")
    validated = validate_envelope(envelope, case_id=expected_case_id if version == VAULT_VERSION
                                  else envelope.get("case_id", ""), ciphertext=ciphertext,
                                  allow_legacy=True)
    grant = next((g for g in validated.envelope["key_grants"] if g["recipient_id"] == recipient_id), None)
    if grant is None:
        raise EnvelopeError("no_key_grant", "no key envelope exists for this recipient")
    try:
        priv_raw = b64url_decode(private_key_b64)
        if len(priv_raw) != RAW_KEY_BYTES:
            raise ValueError
        recipient_priv = X25519PrivateKey.from_private_bytes(priv_raw)
        ephemeral_pub = X25519PublicKey.from_public_bytes(b64url_decode(grant["ephemeral_public_key"]))
        shared = recipient_priv.exchange(ephemeral_pub)
        if validated.version == VAULT_VERSION:
            kek = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=KW_INFO_V2).derive(shared)
            aad = keywrap_aad_v2(recipient_id=recipient_id, key_id=grant["key_id"],
                                 key_version=grant["key_version"],
                                 ephemeral_public_key=grant["ephemeral_public_key"],
                                 case_id=validated.envelope["case_id"],
                                 evidence_id=validated.evidence_id)
        else:
            kek = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=KW_INFO).derive(shared)
            aad = keywrap_aad(recipient_id, grant["key_id"], grant["ephemeral_public_key"])
        try:
            dek = AESGCM(kek).decrypt(b64url_decode(grant["nonce"]), b64url_decode(grant["wrapped_key"]), aad)
        except (InvalidTag, ValueError):
            raise EnvelopeError("key_unwrap_failed", "could not unwrap the evidence key") from None
        if len(dek) != 32:
            raise EnvelopeError("invalid_key_material", "unwrapped key has the wrong length")
        if validated.version == VAULT_VERSION:
            aad = canonical_aad_v2(
                case_id=validated.envelope["case_id"], evidence_id=validated.evidence_id,
                object_id=validated.object_id, mime=validated.mime,
                plaintext_size=validated.plaintext_size, key_id=validated.key_id,
                display_name=validated.display_name,
                plaintext_commitment=validated.plaintext_commitment)
        else:
            aad = canonical_aad(validated.envelope["case_id"], validated.object_id,
                                validated.mime, validated.plaintext_size,
                                validated.envelope["plaintext_sha256"])
        try:
            plaintext = AESGCM(dek).decrypt(validated.nonce, ciphertext, aad)
        except (InvalidTag, ValueError):
            raise EnvelopeError("authentication_failed",
                                "ciphertext, tag, nonce or associated data is invalid") from None
        if validated.version == VAULT_VERSION:
            if compute_plaintext_commitment(dek, plaintext) != validated.plaintext_commitment:
                raise EnvelopeError("authentication_failed",
                                    "plaintext commitment does not match authenticated metadata")
        else:
            if hashlib.sha256(plaintext).hexdigest() != validated.envelope["plaintext_sha256"]:
                raise EnvelopeError("authentication_failed",
                                    "plaintext digest does not match authenticated metadata")
        return plaintext
    except EnvelopeError:
        raise
    except Exception:
        raise EnvelopeError("key_unwrap_failed", "could not process recipient key material") from None


def canonical_envelope_json(envelope: dict) -> str:
    return json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
