"""Generate development keys for the evidence vault and audit checkpoints.

Creates:
  * an independent registry authority Ed25519 key pair (the private key is written ONLY to
    --out-dir, never to the keyring file and never to the repository);
  * signed recipient public-key certificates (register records) for each requested recipient;
  * an Ed25519 audit checkpoint signing key pair;
  * a public keyring JSON with signed records + trusted audit public keys + the authority
    key id. Distribute the authority PUBLIC key to clients separately to pin it.

Usage:
  python scripts/vault_keys.py --out-dir /secure/path --recipients usr_elena,usr_sarah \
    --public-out /secure/path/vault_public_keyring.json

The --out-dir must be outside the repository. Never commit generated private keys or keyring files.
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.vault.key_registry import make_certificate
from app.vault.keys import generate_recipient_keypair

REPO_ROOT = Path(__file__).resolve().parents[2]


def _inside_repo(path: Path) -> bool:
    try:
        path.relative_to(REPO_ROOT)
        return True
    except ValueError:
        return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Generate signed vault recipient registry and audit keys")
    parser.add_argument("--out-dir", required=True, help="directory outside the repo for private keys")
    parser.add_argument("--recipients", default="usr_elena,usr_sarah",
                        help="comma-separated recipient staff ids")
    parser.add_argument("--public-out", help="write the public keyring JSON here")
    parser.add_argument("--audit-key-id", default="audit-key-1")
    parser.add_argument("--authority-key-id", default="registry-authority-1")
    parser.add_argument("--valid-days", type=int, default=365)
    args = parser.parse_args(argv)
    out = Path(args.out_dir).expanduser().resolve()
    if _inside_repo(out):
        raise SystemExit("refusing to write private keys inside the repository; choose an external --out-dir")
    out.mkdir(parents=True, exist_ok=True)

    authority = Ed25519PrivateKey.generate()
    authority_private = authority.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    (out / "registry_authority_signing_key.pem").write_bytes(authority_private)
    try:
        os.chmod(out / "registry_authority_signing_key.pem", 0o600)
    except OSError:
        pass
    authority_public_pem = authority.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
    (out / "registry_authority_public_key.pem").write_text(authority_public_pem, encoding="utf-8")

    now = datetime.now(timezone.utc)
    not_before = (now - timedelta(minutes=5)).isoformat(timespec="seconds")
    not_after = (now + timedelta(days=args.valid_days)).isoformat(timespec="seconds")
    records = []
    for staff_id in [r.strip() for r in args.recipients.split(",") if r.strip()]:
        private_b64, public_b64 = generate_recipient_keypair()
        key_id = f"recipient-{staff_id}-1"
        (out / f"{staff_id}.private.key").write_text(private_b64, encoding="utf-8")
        try:
            os.chmod(out / f"{staff_id}.private.key", 0o600)
        except OSError:
            pass
        records.append(make_certificate(
            authority=authority, authority_key_id=args.authority_key_id, recipient_id=staff_id,
            key_id=key_id, public_key_b64=public_b64, key_version=1, not_before=not_before,
            not_after=not_after))

    audit_key = Ed25519PrivateKey.generate()
    audit_private = audit_key.private_bytes(serialization.Encoding.PEM,
                                            serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption())
    (out / "audit_checkpoint_signing_key.pem").write_bytes(audit_private)
    try:
        os.chmod(out / "audit_checkpoint_signing_key.pem", 0o600)
    except OSError:
        pass
    audit_public = audit_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
    public = {
        "authority_key_id": args.authority_key_id,
        "records": records,
        "keys": {args.audit_key_id: {"public_key_pem": audit_public, "algorithm": "Ed25519",
                                     "status": "active"}},
    }
    payload = json.dumps(public, indent=2)
    if args.public_out:
        Path(args.public_out).write_text(payload, encoding="utf-8")
        print(f"wrote signed public registry to {args.public_out}")
    else:
        print(payload)
    print("Pin this authority public key in clients (VAULT_REGISTRY_AUTHORITY_KEY):")
    print(f"  authority_key_id={args.authority_key_id}")
    print(authority_public_pem)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
