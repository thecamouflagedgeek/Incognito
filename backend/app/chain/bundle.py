"""Verification bundle export (Phase 06).

A self-contained JSON document an independent party can verify with ``app.tools.verify_audit``.
It carries the audit events (including salts and commitments), evidence metadata and optionally the
exact stored ciphertext bytes, signed audit checkpoints, public signing keys and blockchain anchor
references. It never contains private keys, plaintext evidence or reporter identifiers.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone

from app.chain.hashing import content_sha256
from app.vault.envelope import EnvelopeError, validate_envelope

BUNDLE_VERSION = 1


def _checkpoint_service(request):
    return getattr(request.app.state, "checkpoints", None)


def build_verification_bundle(request, case, *, include_evidence: bool = True) -> dict:
    store = request.app.state.store
    chain = request.app.state.chain
    case_id = case.case_id
    events = []
    for ev in chain.verifier.events(case_id):
        events.append({
            "case_id": ev.case_id, "seq": ev.seq, "event_type": ev.event_type,
            "payload": ev.payload, "salt": ev.salt, "commitment": ev.commitment,
            "prev_hash": ev.prev_hash, "entry_hash": ev.entry_hash,
        })
    evidence = []
    for e in case.evidence:
        item = {
            "evidence_id": e.evidence_id, "name": e.name, "mime": e.mime,
            "size": e.size, "sha256": e.sha256, "encrypted": bool(e.encrypted),
            "vault_version": e.vault_version or None, "envelope": e.envelope,
        }
        if include_evidence:
            try:
                ciphertext = store.vault_ciphertext(case_id, e)
                item["ciphertext_sha256"] = content_sha256(ciphertext)
                item["ciphertext_b64"] = base64.b64encode(ciphertext).decode("ascii")
                if e.encrypted and isinstance(e.envelope, dict):
                    try:
                        validated = validate_envelope(e.envelope, case_id=case_id, ciphertext=ciphertext)
                        item["envelope_valid"] = True
                        item["object_id"] = validated.object_id
                    except EnvelopeError as exc:
                        item["envelope_valid"] = False
                        item["envelope_error"] = exc.code
            except Exception:
                item["ciphertext_available"] = False
        evidence.append(item)
    view = chain.verifier.verify(case_id)
    svc = _checkpoint_service(request)
    checkpoints = svc.list(case_id) if svc is not None else []
    public_keys = svc.trusted_public_keys() if svc is not None else []
    settings = chain.settings
    anchoring_mode = view.anchoring_mode
    records = []
    for a in chain.verifier.anchors(case_id):
        records.append({"seq": a.seq, "head": a.head, "tx_hash": a.tx_hash or "",
                        "block_number": a.block_number or 0,
                        "external": anchoring_mode == "live" and bool(a.tx_hash)})
    return {
        "bundle_version": BUNDLE_VERSION,
        "format": "incognito.verification.bundle",
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "verification_scope": "evidence fingerprints + audit hash chain + signed checkpoints + blockchain anchors",
        "case": {"case_id": case_id},
        "application_verification": {
            "local_status": view.verification_status,
            "ok": view.ok,
            "anchoring_mode": anchoring_mode,
        },
        "events": events,
        "evidence": evidence,
        "checkpoints": checkpoints,
        "public_keys": public_keys,
        "anchors": {
            "mode": "polygon_amoy" if anchoring_mode == "live" else "offline_test_chain",
            "network": "polygon-amoy" if anchoring_mode == "live" else "offline-test-chain",
            "registry_address": settings.registry_address if anchoring_mode == "live" else "",
            "records": records,
        },
    }
