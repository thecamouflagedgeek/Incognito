"""Signed audit checkpoints (Phase 06).

A checkpoint is an Ed25519 signature over the canonical audit-chain head for one case at one
sequence number. The signing private key lives outside the repository and database (environment or
file path provided by the operator). Verifiers trust the published public key(s), so an attacker
who can rewrite both audit events and their hashes in the database still cannot forge a checkpoint
for a key they do not hold.

Key rotation is supported by key_id: every checkpoint names the key that signed it and verifiers
look it up in a trusted public-key map that can list several keys.
"""
from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

CHECKPOINT_VERSION = 1
CHECKPOINT_ALGORITHM = "Ed25519"


class CheckpointError(ValueError):
    pass


def canonical_checkpoint_bytes(*, version: int, algorithm: str, key_id: str, case_id: str,
                               seq: int, head: str, created_at: str) -> bytes:
    return json.dumps({
        "v": version, "alg": algorithm, "key_id": key_id, "case_id": case_id,
        "seq": seq, "head": head, "created_at": created_at,
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


@dataclass(frozen=True)
class TrustedKey:
    key_id: str
    public_key_pem: str
    algorithm: str = CHECKPOINT_ALGORITHM
    status: str = "active"


def load_trusted_keys(path: str | Path | None) -> dict[str, TrustedKey]:
    if not path:
        return {}
    p = Path(path)
    if not p.exists():
        raise CheckpointError("trusted audit key file not found")
    data = json.loads(p.read_text(encoding="utf-8"))
    raw = data.get("keys") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        raise CheckpointError("trusted audit keys must be an object under 'keys'")
    out: dict[str, TrustedKey] = {}
    for key_id, item in raw.items():
        if not isinstance(item, dict):
            raise CheckpointError("malformed trusted key entry")
        pem = item.get("public_key_pem")
        if not isinstance(pem, str) or "PRIVATE KEY" in pem:
            raise CheckpointError("trusted key file may contain public keys only")
        try:
            pub = serialization.load_pem_public_key(pem.encode("utf-8"))
        except Exception:
            raise CheckpointError("invalid trusted public key PEM") from None
        if not isinstance(pub, Ed25519PublicKey):
            raise CheckpointError("audit checkpoint keys must be Ed25519")
        out[key_id] = TrustedKey(key_id, pem, item.get("algorithm", CHECKPOINT_ALGORITHM),
                                 item.get("status", "active"))
    return out


def load_signing_key(path: str | Path | None, env_key_b64: str | None = None,
                     key_id: str | None = None) -> tuple[Ed25519PrivateKey, str] | None:
    """Load the checkpoint signing key from a PEM file path or base64 env var. Returns (key, key_id)."""
    raw = None
    if path:
        p = Path(path)
        if not p.exists():
            raise CheckpointError("audit signing key file not found")
        raw = p.read_bytes()
        key_id = key_id or os.environ.get("AUDIT_SIGNING_KEY_ID") or p.stem
    elif env_key_b64:
        try:
            raw = base64.urlsafe_b64decode(env_key_b64.encode("ascii"))
        except Exception:
            raise CheckpointError("AUDIT_SIGNING_KEY_B64 is not valid base64") from None
        key_id = key_id or os.environ.get("AUDIT_SIGNING_KEY_ID") or "audit-signing-key"
    if raw is None:
        return None
    try:
        key = serialization.load_pem_private_key(raw, password=None)
    except Exception:
        try:
            key = serialization.load_der_private_key(raw, password=None)
        except Exception:
            raise CheckpointError("audit signing key must be an Ed25519 PKCS8 PEM/DER key") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise CheckpointError("audit signing key must be Ed25519")
    return key, key_id or "audit-signing-key"


def public_key_pem(key: Ed25519PrivateKey) -> str:
    return key.public_key().public_bytes(serialization.Encoding.PEM,
                                         serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")


class CheckpointSigner:
    def __init__(self, private_key: Ed25519PrivateKey, key_id: str):
        self._key = private_key
        self.key_id = key_id

    @property
    def algorithm(self) -> str:
        return CHECKPOINT_ALGORITHM

    def public_key_pem(self) -> str:
        return public_key_pem(self._key)

    def trusted_key(self) -> TrustedKey:
        return TrustedKey(self.key_id, self.public_key_pem())

    def sign(self, case_id: str, seq: int, head: str, created_at: str | None = None) -> dict[str, Any]:
        if not isinstance(seq, int) or seq < 1:
            raise CheckpointError("checkpoint seq must be a positive integer")
        if not isinstance(head, str) or not head.startswith("0x") or len(head) != 66:
            raise CheckpointError("checkpoint head must be a 32-byte hex hash")
        if not isinstance(case_id, str) or not case_id:
            raise CheckpointError("checkpoint needs a case_id")
        ts = created_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
        message = canonical_checkpoint_bytes(version=CHECKPOINT_VERSION, algorithm=CHECKPOINT_ALGORITHM,
                                             key_id=self.key_id, case_id=case_id, seq=seq, head=head,
                                             created_at=ts)
        signature = self._key.sign(message)
        return {
            "version": CHECKPOINT_VERSION, "algorithm": CHECKPOINT_ALGORITHM, "key_id": self.key_id,
            "case_id": case_id, "seq": seq, "head": head, "created_at": ts,
            "signature": base64.urlsafe_b64encode(signature).decode("ascii"),
        }


@dataclass(frozen=True)
class CheckpointCheck:
    seq: int
    key_id: str
    status: str  # verified | failed | unverified
    reason: str


def verify_checkpoint(checkpoint: Any, trusted_keys: dict[str, TrustedKey],
                      *, require_trusted: bool = True) -> CheckpointCheck:
    if not isinstance(checkpoint, dict):
        return CheckpointCheck(0, "", "failed", "malformed_checkpoint")
    required = {"version", "algorithm", "key_id", "case_id", "seq", "head", "created_at", "signature"}
    if set(checkpoint) != required:
        return CheckpointCheck(int(checkpoint.get("seq") or 0), str(checkpoint.get("key_id") or ""),
                               "failed", "malformed_checkpoint")
    key_id = checkpoint["key_id"]
    seq = checkpoint["seq"]
    if checkpoint["version"] != CHECKPOINT_VERSION or checkpoint["algorithm"] != CHECKPOINT_ALGORITHM:
        return CheckpointCheck(seq, key_id, "failed", "unsupported_checkpoint_version")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        return CheckpointCheck(0, key_id, "failed", "invalid_checkpoint_seq")
    trusted = trusted_keys.get(key_id)
    if trusted is None:
        return CheckpointCheck(seq, key_id, "unverified", "unknown_signing_key")
    if trusted.status == "revoked":
        return CheckpointCheck(seq, key_id, "unverified", "revoked_signing_key")
    if trusted.algorithm != CHECKPOINT_ALGORITHM:
        return CheckpointCheck(seq, key_id, "failed", "algorithm_mismatch")
    try:
        message = canonical_checkpoint_bytes(
            version=checkpoint["version"], algorithm=checkpoint["algorithm"], key_id=key_id,
            case_id=checkpoint["case_id"], seq=seq, head=checkpoint["head"],
            created_at=checkpoint["created_at"])
        signature = base64.urlsafe_b64decode(str(checkpoint["signature"]).encode("ascii"))
        pub = serialization.load_pem_public_key(trusted.public_key_pem.encode("utf-8"))
        assert isinstance(pub, Ed25519PublicKey)
        pub.verify(signature, message)
        return CheckpointCheck(seq, key_id, "verified", "signature_valid")
    except (InvalidSignature, ValueError, TypeError):
        return CheckpointCheck(seq, key_id, "failed", "invalid_signature")
    except Exception:
        return CheckpointCheck(seq, key_id, "unverified", "verification_error")
