"""Vault service: validate/store encrypted evidence and serve authorized key envelopes.

The server never receives a data-encryption key or plaintext for vault evidence. It validates the
signed recipient certificates and the v2 envelope metadata, stores the exact ciphertext bytes in
private storage and records audit events bound to the ciphertext SHA-256, the case and the
encryption version.

Recipient grants are case-scoped: only the assigned investigator and seated committee members who
are not revoked receive key grants. Supervisory roles still have case access for oversight, but get
no automatic key grant. Grants are audited. Revoking a member stops future grants and denies
retrieval; it does not re-wrap or re-encrypt existing evidence (documented limitation).
"""
from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass

from fastapi import HTTPException, Request

from app.chain.hashing import content_sha256
from app.core.supabase_repo import PersistenceError
from app.stub import persist
from app.stub.store import STAFF, Case, Evidence, new_id
from app.vault.envelope import KEY_WRAP_SCHEME, VAULT_VERSION, EnvelopeError, validate_envelope
from app.vault.keys import RecipientKeyring
from app.vault.storage import VaultStorage, VaultStorageError

logger = logging.getLogger("incognito.vault")

SUPERVISORY_ROLES = {"hr_reviewer", "independent_reviewer", "administrator"}
MAX_EVIDENCE_FILES = 5


@dataclass(frozen=True)
class VaultConfig:
    storage: VaultStorage
    keyring: RecipientKeyring


def _recipient_ids(case: Case) -> set[str]:
    """Explicitly authorized recipients for this case: investigator + seated committee, minus revoked."""
    ids = {case.investigator_id}
    ids.update(m["member_id"] for m in case.committee)
    return ids - set(case.revoked_ids)


class VaultService:
    def __init__(self, storage: VaultStorage, keyring: RecipientKeyring):
        self.storage = storage
        self.keyring = keyring

    @property
    def production_storage(self) -> bool:
        return bool(getattr(self.storage, "production", False))

    def public_keys_for_case(self, case: Case) -> list[dict]:
        """Authenticated public keys for recipients explicitly authorized for this case only."""
        allowed = _recipient_ids(case)
        out = []
        for key in self.keyring.recipients_for(allowed):
            cert = dict(key.certificate)
            out.append({
                "recipient_id": key.recipient_id, "key_id": key.key_id,
                "key_version": key.key_version, "role": STAFF.get(key.recipient_id, {}).get("role", ""),
                "scheme": KEY_WRAP_SCHEME, "public_key": key.public_key_b64,
                "certificate": cert,
            })
        return out

    def upload_encrypted(self, request: Request, case: Case, envelope_json: str, ciphertext: bytes) -> Evidence:
        try:
            envelope = json.loads(envelope_json)
        except (TypeError, ValueError):
            raise HTTPException(422, {"reason": "invalid_envelope", "message": "Envelope is not valid JSON."})
        allow_legacy = bool(getattr(request.app.state, "allow_legacy_envelope_v1", False))
        try:
            validated = validate_envelope(envelope, case_id=case.case_id, ciphertext=ciphertext,
                                          allow_legacy=allow_legacy)
        except EnvelopeError as exc:
            status = 413 if exc.code == "file_too_large" else 415 if exc.code == "unsupported_type" else 422
            raise HTTPException(status, {"reason": exc.code, "message": str(exc)})
        if validated.version != VAULT_VERSION:
            raise HTTPException(422, {"reason": "unsupported_version",
                                      "message": "New evidence must use envelope version 2."})
        # Case-scoped recipient authorization, checked when grants are created.
        allowed = _recipient_ids(case)
        for rid in validated.recipients:
            key = self.keyring.get(rid)
            if key is None or rid not in allowed:
                raise HTTPException(422, {"reason": "unknown_recipient",
                                          "message": "A key grant names an unauthorized recipient."})
            grant = next(g for g in validated.envelope["key_grants"] if g["recipient_id"] == rid)
            if grant["key_id"] != key.key_id:
                raise HTTPException(422, {"reason": "stale_recipient_key",
                                          "message": "A key grant uses a recipient key id that is not current."})
            if grant["key_version"] != key.key_version:
                raise HTTPException(422, {"reason": "stale_recipient_key_version",
                                          "message": "A key grant uses a stale recipient key version."})
        store = request.app.state.store
        if len(case.evidence) >= MAX_EVIDENCE_FILES:
            raise HTTPException(413, {"reason": "too_many_files"})
        if any(e.encrypted and e.envelope and e.envelope.get("object_id") == validated.object_id
               for e in case.evidence):
            raise HTTPException(409, {"reason": "duplicate_object",
                                      "message": "This encrypted object was already submitted."})
        evidence_id = validated.evidence_id
        if not evidence_id:
            evidence_id = new_id("EVD")
        if any(e.evidence_id == evidence_id for e in case.evidence):
            raise HTTPException(409, {"reason": "duplicate_evidence_id",
                                      "message": "This evidence identifier was already submitted."})
        ciphertext_sha = content_sha256(ciphertext)
        ev = Evidence(
            evidence_id=evidence_id, name=validated.display_name, mime=validated.mime,
            size=validated.plaintext_size, sha256=ciphertext_sha, content_b64="",
            encrypted=True, envelope=validated.envelope, vault_version=validated.version,
            ciphertext_size=len(ciphertext), plaintext_size=validated.plaintext_size,
            plaintext_sha256="", lifecycle="pending",
        )
        recipients = [g["recipient_id"] for g in validated.envelope["key_grants"]]
        key_ids = [f"{g['recipient_id']}:{g['key_id']}:v{g['key_version']}"
                   for g in validated.envelope["key_grants"]]
        sealed_data = {
            "evidence_id": evidence_id, "content_sha256": ciphertext_sha,
            "size": len(ciphertext), "plaintext_size": validated.plaintext_size,
            "mime": validated.mime, "encrypted": True, "vault_version": validated.version,
            "object_id": validated.object_id, "recipients": recipients,
        }
        grant_data = {"evidence_id": evidence_id, "recipients": recipients, "key_ids": key_ids}
        return self._store_evidence(request, case, ev, ciphertext, sealed_data, grant_data,
                                    recipients)

    # ---- staged persistence --------------------------------------------------------------------------------------

    def _store_evidence(self, request: Request, case: Case, ev: Evidence, ciphertext: bytes,
                        sealed_data: dict, grant_data: dict, recipients: list[str]) -> Evidence:
        store = request.app.state.store
        repo = store.supabase
        with store.lock:
            try:
                stored_location = self.storage.put(case.case_id, ev.evidence_id, ciphertext, ev.mime)
            except VaultStorageError:
                logger.error("vault storage write failed for %s", case.case_id)
                raise HTTPException(503, {"reason": "vault_storage_unavailable",
                                          "message": "Private evidence storage is unavailable."}) from None
            if repo is None:
                return self._store_local(request, case, ev, stored_location, sealed_data, grant_data)
            return self._store_persistent(request, case, ev, stored_location, sealed_data, grant_data)

    def _store_local(self, request: Request, case: Case, ev: Evidence, stored_location: str,
                     sealed_data: dict, grant_data: dict) -> Evidence:
        store = request.app.state.store
        audit = request.app.state.chain.audit
        try:
            with persist.write(request, case):
                case.evidence.append(ev)
                audit.record(case.case_id, "evidence_sealed", sealed_data)
                audit.record(case.case_id, "evidence_key_granted", grant_data)
                store.save()
            ev.lifecycle = "committed"
        except BaseException:
            if ev in case.evidence:
                case.evidence.remove(ev)
            try:
                self.storage.delete(case.case_id, ev.evidence_id)
            except Exception:
                logger.error("could not remove orphaned vault object for %s", ev.evidence_id)
            raise
        return ev

    def _store_persistent(self, request: Request, case: Case, ev: Evidence, stored_location: str,
                          sealed_data: dict, grant_data: dict) -> Evidence:
        repo = request.app.state.store.supabase
        audit = request.app.state.chain.audit
        audited = False
        try:
            case.evidence.append(ev)  # lifecycle: pending (never exposed before commit)
            repo.save_evidence_metadata(case.case_id, ev.evidence_id, ev.mime, ev.plaintext_size,
                                        ev.sha256, ev.envelope, env_location=stored_location)
            repo.save_report(case)  # workflow state records lifecycle=pending
            audit.record(case.case_id, "evidence_sealed", sealed_data)
            audit.record(case.case_id, "evidence_key_granted", grant_data)
            audited = True
            ev.lifecycle = "committed"
            repo.save_report(case)  # commit marker
            return ev
        except BaseException as exc:
            if not audited:
                # Compensating cleanup: object storage, metadata row and workflow state stay consistent.
                if ev in case.evidence:
                    case.evidence.remove(ev)
                try:
                    repo.delete_evidence_metadata(case.case_id, ev.evidence_id)
                except Exception:
                    logger.error("could not remove vault metadata row for %s", ev.evidence_id)
                try:
                    self.storage.delete(case.case_id, ev.evidence_id)
                except Exception:
                    logger.error("could not remove orphaned vault object for %s", ev.evidence_id)
                try:
                    repo.save_report(case)
                except Exception:
                    logger.error("could not restore workflow state after failed evidence write")
            else:
                # Audit already recorded; leave the pending record for deterministic recovery/marking.
                logger.error("vault evidence %s committed audit but final state save failed", ev.evidence_id)
            if isinstance(exc, HTTPException):
                raise
            logger.error("vault evidence persistence failed for %s: %s", ev.evidence_id, type(exc).__name__)
            raise HTTPException(503, {"reason": "persistence_failed",
                                      "message": "The evidence could not be saved; nothing was committed."}) from None

    def get_encrypted(self, case: Case, evidence_id: str) -> tuple[Evidence, bytes]:
        ev = next((e for e in case.evidence if e.evidence_id == evidence_id), None)
        if ev is None or not ev.encrypted or ev.lifecycle != "committed":
            raise HTTPException(404, {"reason": "evidence_not_found"})
        try:
            ciphertext = self.storage.get(case.case_id, evidence_id)
        except Exception:
            raise HTTPException(503, {"reason": "vault_storage_unavailable",
                                      "message": "Private evidence storage is unavailable."})
        return ev, ciphertext

    @staticmethod
    def envelope_response(case: Case, ev: Evidence, ciphertext: bytes) -> dict:
        return {
            "case_id": case.case_id, "evidence_id": ev.evidence_id, "name": ev.name,
            "mime": ev.mime, "size": ev.plaintext_size, "sha256": ev.sha256,
            "ciphertext_sha256": content_sha256(ciphertext),
            "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
            "encrypted": True, "vault_version": ev.vault_version, "envelope": ev.envelope,
        }


def build_vault(request: Request) -> VaultService | None:
    return getattr(request.app.state, "vault", None)
