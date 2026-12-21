"""Recipient public-key registry for the encrypted vault.

Only public keys may live here. Each key is a signed record from an independent registry authority
(Ed25519). The authority private key is never loaded by this module, never stored in the keyring
and never placed in the repository: the server is given only the authority public key
(``VAULT_REGISTRY_AUTHORITY_KEY_PATH`` / ``_B64``) and verifies every record.

Investigator private keys stay in the investigator's own keystore (browser session / OS keychain /
external KMS) and are never accepted by or stored in this service. Missing or invalid registry
material fails closed. Production identity provisioning still depends on completed staff
authentication; see docs/SECURE_EVIDENCE_AND_INTEGRITY.md.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey

from app.vault.envelope import RAW_KEY_BYTES, b64url, b64url_decode
from app.vault.key_registry import (RegistryError, load_authority_public_key, load_registry_file,
                                    sign_rotation_chain)

STAFF_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


class KeyringError(ValueError):
    pass


@dataclass(frozen=True)
class RecipientKey:
    recipient_id: str
    key_id: str
    role: str
    public_key_b64: str
    key_version: int = 1
    certificate: dict = field(default_factory=dict)

    @property
    def key_version_int(self) -> int:
        return int(self.key_version)


class RecipientKeyring:
    def __init__(self, keys: dict[str, RecipientKey] | None = None,
                 authority_key_id: str | None = None,
                 audit_keys: dict | None = None, records: list[dict] | None = None):
        self._keys = dict(keys or {})
        self.authority_key_id = authority_key_id
        self.audit_keys = dict(audit_keys or {})
        self.records = list(records or [])

    @classmethod
    def from_registry(cls, path: str | Path | None, authority_public: Ed25519PublicKey | None = None,
                      *, now=None) -> "RecipientKeyring":
        """Load a signed registry. Unsigned keyrings are rejected (fail closed)."""
        if not path:
            return cls({})
        if authority_public is None:
            raise KeyringError("registry authority public key is not configured")
        try:
            reg = load_registry_file(path, authority_public)
            active = sign_rotation_chain(reg.records, authority_public, now=now)
        except RegistryError as exc:
            raise KeyringError(f"{exc.code}: {exc}") from None
        except Exception:
            raise KeyringError("signed recipient registry could not be loaded") from None
        keys: dict[str, RecipientKey] = {}
        for recipient_id, cert in active.items():
            if not isinstance(recipient_id, str) or not STAFF_ID.match(recipient_id):
                raise KeyringError("invalid recipient id in registry")
            if cert.get("authority_key_id") != reg.authority_key_id:
                raise KeyringError("registry record authority does not match registry")
            try:
                raw_pub = b64url_decode(cert["public_key"])
                if len(raw_pub) != RAW_KEY_BYTES:
                    raise ValueError
                X25519PublicKey.from_public_bytes(raw_pub)
            except Exception:
                raise KeyringError("recipient public key must be a base64url 32-byte X25519 key") from None
            keys[recipient_id] = RecipientKey(
                recipient_id=recipient_id, key_id=cert["key_id"], role="",
                public_key_b64=cert["public_key"], key_version=int(cert["key_version"]),
                certificate=dict(cert))
        return cls(keys, authority_key_id=reg.authority_key_id, audit_keys=reg.audit_keys,
                   records=[dict(r) for r in reg.records])

    def __len__(self) -> int:
        return len(self._keys)

    def get(self, recipient_id: str) -> RecipientKey | None:
        return self._keys.get(recipient_id)

    def recipients_for(self, allowed_ids: set[str]) -> list[RecipientKey]:
        return [k for rid, k in self._keys.items() if rid in allowed_ids]

    def all_recipients(self) -> list[RecipientKey]:
        return list(self._keys.values())


def load_keyring(path: str | Path | None, authority_pem: str | None, *, now=None) -> RecipientKeyring:
    authority = load_authority_public_key(authority_pem) if authority_pem else None
    return RecipientKeyring.from_registry(path, authority, now=now)


def generate_recipient_keypair() -> tuple[str, str]:
    """Development helper: returns (private_key_b64url, public_key_b64url)."""
    private = X25519PrivateKey.generate()
    priv_b64 = b64url(private.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                            serialization.NoEncryption()))
    pub_b64 = b64url(private.public_key().public_bytes(serialization.Encoding.Raw,
                                                       serialization.PublicFormat.Raw))
    return priv_b64, pub_b64
