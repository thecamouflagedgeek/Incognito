"""Evidence integrity verification report.

Separates:
  * ciphertext integrity: SHA-256 of the exact stored ciphertext bytes vs the recorded fingerprint,
    bound to the case, evidence id, encryption version and audit event;
  * envelope validity: metadata consistency (nonce length, key grants, declared MIME, sizes);
  * plaintext verification after authorized decryption: done on the client using the authenticated
    plaintext SHA-256 carried in the AES-GCM AAD (never trusted server-side).

A matching hash proves the bytes match a previously recorded digest. It does not prove who created
the evidence or that the original submission was truthful.
"""
from __future__ import annotations

from app.chain.hashing import content_sha256
from app.chain.verifier import FAILED, NOT_ANCHORED, PARTIAL, UNVERIFIED, VERIFIED
from app.vault.envelope import EnvelopeError, validate_envelope


def verify_evidence(request, case, ev) -> dict:
    store = request.app.state.store
    chain = request.app.state.chain
    checks: dict[str, dict] = {}

    ciphertext = None
    try:
        ciphertext = store.vault_ciphertext(case.case_id, ev)
        checks["storage_available"] = {"ok": True}
    except Exception:
        checks["storage_available"] = {"ok": False, "detail": "stored evidence bytes could not be read"}

    recomputed = content_sha256(ciphertext) if ciphertext is not None else None
    fingerprint_ok = recomputed is not None and recomputed == ev.sha256
    checks["ciphertext_fingerprint"] = {"ok": fingerprint_ok, "expected": ev.sha256,
                                        "recomputed": recomputed}
    storage_ok = checks["storage_available"]["ok"]

    envelope_ok = True
    envelope_detail = None
    if ev.encrypted:
        if not storage_ok:
            # Without the stored ciphertext the envelope cannot be checked; this is missing
            # material (UNVERIFIED), not a proven envelope failure.
            checks["envelope"] = {"ok": None, "detail": "ciphertext_unavailable"}
        else:
            try:
                validated = validate_envelope(ev.envelope, case_id=case.case_id, ciphertext=ciphertext or b"")
                envelope_ok = validated.version == (ev.vault_version or validated.version)
                if not envelope_ok:
                    envelope_detail = "encryption_version_mismatch"
                checks["envelope"] = {"ok": envelope_ok, "version": validated.version,
                                      "algorithm": "AES-256-GCM", "recipients": list(validated.recipients),
                                      "detail": envelope_detail}
            except EnvelopeError as exc:
                envelope_ok = False
                checks["envelope"] = {"ok": False, "detail": exc.code}
    else:
        checks["envelope"] = {"ok": None, "detail": "legacy_server_encrypted_evidence"}

    # Cross-case substitution: the same client object id or fingerprint must not belong to another case.
    substitution = False
    if ev.encrypted and isinstance(ev.envelope, dict):
        object_id = ev.envelope.get("object_id")
        for other in store.cases.values():
            if other.case_id == case.case_id:
                continue
            for oe in other.evidence:
                if oe.encrypted and isinstance(oe.envelope, dict) and oe.envelope.get("object_id") == object_id:
                    substitution = True
    checks["cross_case_binding"] = {"ok": not substitution and (not ev.encrypted or
                                     (isinstance(ev.envelope, dict) and ev.envelope.get("case_id") == case.case_id)),
                                     "detail": "object id reused across cases" if substitution else None}

    # Audit record consistency: evidence_sealed event for this evidence id, bound to the fingerprint
    # and encryption version, and its chain status.
    verification = chain.verifier.verify(case.case_id)
    events = {e.seq: e for e in chain.verifier.events(case.case_id)}
    sealed = None
    for check in verification.events:
        stored = events.get(check.seq)
        if stored and stored.event_type == "evidence_sealed":
            data = stored.payload.get("data", {})
            if data.get("evidence_id") == ev.evidence_id:
                sealed = (check, data)
    if sealed is None:
        checks["audit_record"] = {"ok": False, "detail": "no evidence_sealed audit event for this evidence"}
        event_status = None
    else:
        check, data = sealed
        mismatches = []
        if data.get("content_sha256") != ev.sha256:
            mismatches.append("content_sha256")
        if data.get("mime") is not None and data.get("mime") != ev.mime:
            mismatches.append("mime")
        if data.get("vault_version") is not None and data.get("vault_version") != ev.vault_version:
            mismatches.append("vault_version")
        if ev.encrypted and isinstance(ev.envelope, dict):
            if data.get("object_id") is not None and data.get("object_id") != ev.envelope.get("object_id"):
                mismatches.append("object_id")
            if data.get("plaintext_size") is not None \
                    and data.get("plaintext_size") != ev.plaintext_size:
                mismatches.append("plaintext_size")
        elif ev.encrypted:
            mismatches.append("envelope_missing")
        data_ok = not mismatches
        checks["audit_record"] = {"ok": data_ok, "event_seq": check.seq, "event_status": check.status,
                                  "commitment_ok": check.commitment_ok, "chain_ok": check.chain_ok,
                                  "content_ok": check.content_ok, "mismatches": mismatches}
        event_status = check.status

    # Unreadable storage is missing material (UNVERIFIED), not a proven cryptographic mismatch.
    cryptographic_mismatch = ((storage_ok and not fingerprint_ok) or
                              (storage_ok and ev.encrypted and not envelope_ok) or substitution)
    proven_audit_tamper = (sealed is not None and not checks["audit_record"]["ok"]
                           and event_status in ("tampered", "chain_broken", "anchor_mismatch"))
    audit_ok = sealed is not None and checks["audit_record"]["ok"] and event_status in ("verified", "pending_anchor")
    if cryptographic_mismatch or proven_audit_tamper:
        status = FAILED
    elif not storage_ok or sealed is None or (ev.encrypted and not envelope_ok):
        status = UNVERIFIED
    elif not audit_ok:
        status = FAILED
    elif verification.verification_status == NOT_ANCHORED or event_status == "pending_anchor":
        status = NOT_ANCHORED
    elif verification.verification_status in (PARTIAL, UNVERIFIED):
        status = PARTIAL
    else:
        status = VERIFIED

    return {
        "evidence_id": ev.evidence_id, "case_id": case.case_id, "encrypted": bool(ev.encrypted),
        "sha256": ev.sha256, "vault_version": ev.vault_version or None,
        "status": status, "checks": checks,
        "audit_chain_status": verification.verification_status,
        "note": "A matching hash shows the bytes match an earlier digest; it is not proof of origin or truthfulness.",
    }
