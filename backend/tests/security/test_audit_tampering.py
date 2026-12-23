"""Phase 07 D: audit tampering simulations (in-memory chain, checkpoints, bundle verifier)."""
from __future__ import annotations

import copy
import dataclasses
import json
from pathlib import Path

import pytest

from app.chain.checkpoints import (CheckpointSigner, TrustedKey, load_trusted_keys, verify_checkpoint)
from app.chain.hashing import case_key, commitment, content_sha256, entry_hash
from app.integrity.evidence import verify_evidence
from app.tools import verify_audit
from app.tools.verify_audit import verify_bundle
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tests.security.conftest import (STAFF_ELENA, STAFF_SARAH, AUDIT_KEY_ID, auth, submit,
                                     upload_vault)


def _events(client, case_id):
    return client.app.state.chain.audit._repo._events[case_id]


def _set_events(client, case_id, events):
    client.app.state.chain.audit._repo._events[case_id] = events


def _verify_api(client, case_id, token):
    r = client.get(f"/audit/cases/{case_id}/verify", headers=auth(token))
    assert r.status_code == 200, r.text
    return r.json()


def _integrity(client, case_id):
    r = client.get(f"/hr/cases/{case_id}/integrity", headers=STAFF_ELENA)
    assert r.status_code == 200, r.text
    return r.json()


def _bundle(client, case_id):
    r = client.get(f"/hr/cases/{case_id}/verification-bundle", headers=STAFF_ELENA)
    assert r.status_code == 200, r.text
    return r.json()


def _trusted(keys):
    return load_trusted_keys(keys.keyring_path)


def _setup_case(client):
    case_id, token = submit(client)
    upload_vault(client, case_id, token)
    return case_id, token


def _all_events_clean(view):
    return view["verification_status"] == "NOT_ANCHORED" and view["ok"] is True


def test_baseline_chain_and_bundle_verify(client, keys):
    case_id, token = _setup_case(client)
    view = _verify_api(client, case_id, token)
    assert view["verification_status"] == "NOT_ANCHORED" and view["ok"] is True
    assert all(e["status"] in ("verified", "pending_anchor") for e in view["events"])
    r = client.post(f"/hr/cases/{case_id}/checkpoint", headers=STAFF_SARAH)
    assert r.status_code == 201, r.text
    bundle = _bundle(client, case_id)
    report = verify_bundle(bundle, trusted_keys=_trusted(keys), trusted_source="provided")
    assert report["status"] == "NOT_ANCHORED"
    assert report["components"] == {
        "audit_chain": "VERIFIED", "evidence": "VERIFIED", "checkpoints": "VERIFIED",
        "blockchain_anchors": "NOT_ANCHORED"}


def test_changing_event_contents_is_detected(client, keys):
    case_id, token = _setup_case(client)
    events = _events(client, case_id)
    stored = events[1]
    payload = copy.deepcopy(stored.payload)
    payload["data"]["mime"] = "application/pdf"
    events[1] = dataclasses.replace(stored, payload=payload)
    view = _verify_api(client, case_id, token)
    assert view["verification_status"] == "FAILED" and view["ok"] is False
    assert any(e["status"] == "tampered" for e in view["events"])
    bundle = _bundle(client, case_id)
    report = verify_bundle(bundle, trusted_keys=_trusted(keys), trusted_source="provided")
    assert report["status"] == "FAILED" and report["audit_chain"]["status"] == "FAILED"


def test_modifying_stored_event_hash_is_detected(client, keys):
    case_id, token = _setup_case(client)
    events = _events(client, case_id)
    ev = events[1]
    events[1] = dataclasses.replace(ev, entry_hash="0x" + "ab" * 32)
    view = _verify_api(client, case_id, token)
    assert view["verification_status"] == "FAILED"
    statuses = [e["status"] for e in view["events"]]
    assert "chain_broken" in statuses
    report = verify_bundle(_bundle(client, case_id), trusted_keys=_trusted(keys), trusted_source="provided")
    assert report["status"] == "FAILED" and report["components"]["audit_chain"] == "FAILED"


def test_removing_an_event_is_detected(client, keys):
    case_id, token = _setup_case(client)
    events = _events(client, case_id)
    assert len(events) >= 3
    _set_events(client, case_id, [events[0]] + events[2:])
    view = _verify_api(client, case_id, token)
    assert view["verification_status"] == "FAILED" and view["ok"] is False
    assert any(e["status"] in ("chain_broken", "tampered") for e in view["events"])
    report = verify_bundle(_bundle(client, case_id), trusted_keys=_trusted(keys), trusted_source="provided")
    assert report["status"] == "FAILED"


def test_reordering_events_is_detected(client, keys):
    case_id, token = _setup_case(client)
    events = _events(client, case_id)
    swapped = list(events)
    swapped[1], swapped[2] = swapped[2], swapped[1]
    _set_events(client, case_id, swapped)
    view = _verify_api(client, case_id, token)
    assert view["verification_status"] == "FAILED"
    report = verify_bundle(_bundle(client, case_id), trusted_keys=_trusted(keys), trusted_source="provided")
    assert report["status"] == "FAILED" and report["audit_chain"]["status"] == "FAILED"


def test_duplicate_sequence_numbers_are_detected(client, keys):
    case_id, token = _setup_case(client)
    events = _events(client, case_id)
    dup = dataclasses.replace(events[1], seq=events[0].seq)
    _set_events(client, case_id, [events[0], dup] + events[2:])
    view = _verify_api(client, case_id, token)
    assert view["verification_status"] == "FAILED"
    report = verify_bundle(_bundle(client, case_id), trusted_keys=_trusted(keys), trusted_source="provided")
    assert report["status"] == "FAILED"
    assert any("duplicate" in e or "discontinuity" in e for e in report["audit_chain"]["errors"])


def test_breaking_previous_hash_reference_is_detected(client, keys):
    case_id, token = _setup_case(client)
    events = _events(client, case_id)
    ev = events[1]
    events[1] = dataclasses.replace(ev, prev_hash="0x" + "cd" * 32)
    # Even if the entry hash is recomputed for the new prev_hash, the chain still breaks at this link
    # and the verifier rejects; a pure prev_hash edit without rehashing also fails.
    view = _verify_api(client, case_id, token)
    assert view["verification_status"] == "FAILED"
    assert "chain_broken" in [e["status"] for e in view["events"]]


def test_changing_timestamps_is_detected(client, keys):
    case_id, token = _setup_case(client)
    events = _events(client, case_id)
    stored = events[0]
    payload = copy.deepcopy(stored.payload)
    payload["at"] = "2000-01-01T00:00:00+00:00"
    events[0] = dataclasses.replace(stored, payload=payload)
    view = _verify_api(client, case_id, token)
    assert view["verification_status"] == "FAILED"
    assert view["events"][0]["status"] == "tampered"


def test_replacing_signed_checkpoint_is_detected(client, keys):
    case_id, token = _setup_case(client)
    assert client.post(f"/hr/cases/{case_id}/checkpoint", headers=STAFF_SARAH).status_code == 201
    cp_svc = client.app.state.checkpoints
    cp = cp_svc.list(case_id)[0]
    # Replace checkpoint store contents with a forged signature.
    forged = {**cp, "signature": cp["signature"][:-4] + "AAAA"}
    cp_svc.repo._by_case[case_id] = [forged]
    report = verify_bundle(_bundle(client, case_id), trusted_keys=_trusted(keys), trusted_source="provided")
    assert report["status"] == "FAILED"
    assert report["components"]["checkpoints"] == "FAILED"
    # Replacing the head with a different (re-signed-for-another-chain) head also fails verification.
    other_head = "0x" + "11" * 32
    signer = cp_svc.signer
    cp_svc.repo._by_case[case_id] = [signer.sign(case_id, cp["seq"], other_head)]
    report2 = verify_bundle(_bundle(client, case_id), trusted_keys=_trusted(keys), trusted_source="provided")
    assert report2["status"] == "FAILED"
    assert any("head does not match recomputed chain" in e for e in report2["checkpoints"]["errors"])
    assert any(i["detail"] == "checkpoint_head_mismatch" for i in report2["checkpoints"]["items"])


def test_invalid_or_untrusted_signing_key_checkpoint(client, keys):
    case_id, token = _setup_case(client)
    assert client.post(f"/hr/cases/{case_id}/checkpoint", headers=STAFF_SARAH).status_code == 201
    cp = client.app.state.checkpoints.list(case_id)[0]
    # Signed by an attacker's key (not in trusted set): unverified, never verified.
    # Same key_id but signed by an attacker key -> invalid signature -> FAILED.
    forged = CheckpointSigner(Ed25519PrivateKey.generate(), AUDIT_KEY_ID)
    client.app.state.checkpoints.repo._by_case[case_id] = [
        forged.sign(case_id, cp["seq"], cp["head"])]
    report_forged = verify_bundle(_bundle(client, case_id), trusted_keys=_trusted(keys),
                                  trusted_source="provided")
    assert report_forged["status"] == "FAILED"
    assert report_forged["components"]["checkpoints"] == "FAILED"
    # Signed by an unknown key -> unverified (not failed, not verified).
    rogue = CheckpointSigner(Ed25519PrivateKey.generate(), "audit-rogue-key")
    rogue_cp = rogue.sign(case_id, cp["seq"], cp["head"])
    client.app.state.checkpoints.repo._by_case[case_id] = [rogue_cp]
    report = verify_bundle(_bundle(client, case_id), trusted_keys=_trusted(keys), trusted_source="provided")
    assert report["status"] == "UNVERIFIED"
    assert report["components"]["checkpoints"] == "UNVERIFIED"
    # Bundle-supplied public keys are not a trusted source; a checkpoint under such a key stays unverified.
    bundle_with_rogue = _bundle(client, case_id)
    bundle_with_rogue["public_keys"].append({"key_id": "audit-rogue-key", "algorithm": "Ed25519",
                                             "public_key_pem": rogue.public_key_pem(), "status": "active"})
    report2 = verify_bundle(bundle_with_rogue, trusted_keys=None, trusted_source="bundle")
    assert report2["components"]["checkpoints"] == "UNVERIFIED"
    assert report2["status"] == "UNVERIFIED"
    # Unknown key id.
    check = verify_checkpoint({**cp, "key_id": "unknown-key"}, _trusted(keys))
    assert check.status == "unverified" and check.reason == "unknown_signing_key"


def test_key_rotation_keeps_old_and_new_checkpoints_valid(client, keys, tmp_path):
    case_id, token = _setup_case(client)
    old_signer = client.app.state.checkpoints.signer
    old_cp = client.app.state.checkpoints.create(case_id, client.app.state.chain)
    # Rotate: new key id + keypair, trust store contains both public keys.
    new_private = Ed25519PrivateKey.generate()
    new_pem = new_private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption())
    (tmp_path / "audit_signing_key.pem").write_bytes(new_pem)
    from app.chain.checkpoints import load_signing_key
    key, key_id = load_signing_key(tmp_path / "audit_signing_key.pem", key_id="audit-test-2")
    client.app.state.checkpoints.signer = CheckpointSigner(key, key_id)
    trusted = _trusted(keys)
    trusted["audit-test-2"] = TrustedKey("audit-test-2", client.app.state.checkpoints.signer.public_key_pem())
    new_cp = client.app.state.checkpoints.create(case_id, client.app.state.chain)
    assert verify_checkpoint(old_cp, trusted).status == "verified"
    assert verify_checkpoint(new_cp, trusted).status == "verified"
    assert old_cp["key_id"] == AUDIT_KEY_ID and new_cp["key_id"] == "audit-test-2"
    # Old key alone does not validate the new checkpoint.
    bundle = _bundle(client, case_id)
    report = verify_bundle(bundle, trusted_keys=_trusted(keys), trusted_source="provided")
    assert report["components"]["checkpoints"] == "UNVERIFIED"  # new key not yet in trusted file


def test_modified_evidence_fingerprint_and_substitution_detected(client):
    case_id, token = submit(client)
    info, envelope, ciphertext = upload_vault(client, case_id, token)
    ev = client.app.state.store.cases[case_id].evidence[0]
    original_sha = ev.sha256
    ev.sha256 = "0" * 64
    r = client.get(f"/hr/cases/{case_id}/evidence/{ev.evidence_id}/verify", headers=STAFF_ELENA)
    assert r.status_code == 200
    body = r.json()
    assert body["verified"] is False and body["verificationStatus"] == "FAILED"
    assert body["checks"]["ciphertext_fingerprint"]["ok"] is False
    # Restore, then substitute evidence metadata from another case.
    ev.sha256 = original_sha
    case_b, token_b = submit(client)
    env_b, _ = __import__("tests.security.conftest", fromlist=["encrypt_for_case"]).encrypt_for_case(
        client, case_b, token_b, b"other case")
    ev.envelope = env_b
    ev.vault_version = 1
    r2 = client.get(f"/hr/cases/{case_id}/evidence/{ev.evidence_id}/verify", headers=STAFF_ELENA)
    body2 = r2.json()
    assert body2["verified"] is False and body2["verificationStatus"] == "FAILED"
    assert body2["checks"]["cross_case_binding"]["ok"] is False or body2["checks"]["audit_record"]["ok"] is False


def test_modified_evidence_fingerprint_in_bundle_fails(client, keys):
    case_id, token = _setup_case(client)
    bundle = _bundle(client, case_id)
    # Attacker edits the evidence fingerprint and re-signs nothing: audit binding still catches it.
    bundle["evidence"][0]["sha256"] = "f" * 64
    report = verify_bundle(bundle, trusted_keys=_trusted(keys), trusted_source="provided")
    assert report["status"] == "FAILED"
    # Attacker modifies ciphertext bytes inside the bundle.
    bundle2 = _bundle(client, case_id)
    ct_b64 = bundle2["evidence"][0]["ciphertext_b64"]
    raw = bytearray(__import__("base64").b64decode(ct_b64))
    raw[0] ^= 0x01
    bundle2["evidence"][0]["ciphertext_b64"] = __import__("base64").b64encode(bytes(raw)).decode()
    report2 = verify_bundle(bundle2, trusted_keys=_trusted(keys), trusted_source="provided")
    assert report2["status"] == "FAILED" and report2["components"]["evidence"] == "FAILED"


def test_standalone_verifier_rejects_tampered_bundle_and_cli_exit_codes(tmp_path, client, keys):
    case_id, token = _setup_case(client)
    assert client.post(f"/hr/cases/{case_id}/checkpoint", headers=STAFF_SARAH).status_code == 201
    bundle = _bundle(client, case_id)
    good = tmp_path / "good.json"
    good.write_text(json.dumps(bundle), encoding="utf-8")
    assert verify_audit.main(["--bundle", str(good), "--trusted-keys", str(keys.keyring_path)]) == 2
    # Tamper with an event payload inside the bundle: verifier must fail, exit code 1.
    bad_bundle = copy.deepcopy(bundle)
    bad_bundle["events"][1]["payload"]["data"]["mime"] = "text/plain; forged"
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(bad_bundle), encoding="utf-8")
    assert verify_audit.main(["--bundle", str(bad), "--trusted-keys", str(keys.keyring_path)]) == 1
    # Schema error / invalid JSON.
    (tmp_path / "schema.json").write_text('{"schema": "nope"}', encoding="utf-8")
    assert verify_audit.main(["--bundle", str(tmp_path / "schema.json")]) == 1
    (tmp_path / "notjson.json").write_text("{", encoding="utf-8")
    assert verify_audit.main(["--bundle", str(tmp_path / "notjson.json")]) == 1


def test_wrong_blockchain_reference_in_bundle_fails(client, keys):
    case_id, token = _setup_case(client)
    bundle = _bundle(client, case_id)
    bundle["anchors"] = {
        "mode": "polygon_amoy", "network": "polygon-amoy",
        "registry_address": "0x0000000000000000000000000000000000000001",
        "records": [{"seq": 1, "head": bundle["events"][0]["entry_hash"],
                     "tx_hash": "not-a-transaction-hash", "block_number": 1, "external": True}],
    }
    report = verify_bundle(bundle, trusted_keys=_trusted(keys), trusted_source="provided")
    assert report["status"] == "FAILED"
    assert report["components"]["blockchain_anchors"] == "FAILED"
    assert any("invalid transaction hash" in e for e in report["blockchain_anchors"]["errors"])
