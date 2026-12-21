"""Standalone verification of an exported INCOGNITO verification bundle.

Usage:
  python -m app.tools.verify_audit --bundle bundle.json --trusted-keys audit_public_keys.json
  python -m app.tools.verify_audit --bundle bundle.json --trusted-keys keys.json \
      --rpc-url <amoy rpc> --registry-address 0x... --chain-id 80002

It does not trust any status produced by the application: it recomputes audit commitments and
entry hashes, evidence fingerprints, envelope validity and evidence/audit linkage, checkpoint
signatures and (when a live RPC is configured) on-chain anchors directly from the bundle contents.
Blockchain checks use only operator-supplied RPC URL, contract address and expected chain id; a
contract address claimed inside the bundle is never trusted. An offline chain is reported as
NOT_ANCHORED, never as verified.

Exit codes: 0 VERIFIED, 2 NOT_ANCHORED or PARTIAL, 1 FAILED or UNVERIFIED.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from eth_utils import keccak

from app.chain.checkpoints import TrustedKey, load_trusted_keys, verify_checkpoint
from app.chain.hashing import (ZERO_HASH, canonical_bytes, case_key, commitment, content_sha256,
                               entry_hash, from_hex)
from app.vault.envelope import EnvelopeError, validate_envelope

BUNDLE_VERSION = 1
STATUS_VERIFIED = "VERIFIED"
STATUS_FAILED = "FAILED"
STATUS_UNVERIFIED = "UNVERIFIED"
STATUS_NOT_ANCHORED = "NOT_ANCHORED"
STATUS_PARTIAL = "PARTIAL"
POLYGON_AMOY_CHAIN_ID = 80002
ANCHORED_TOPIC = "0x" + keccak(text="Anchored(bytes32,uint64,bytes32,uint256)").hex()


def _validate_schema(bundle: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(bundle, dict):
        return ["bundle must be a JSON object"]
    if bundle.get("bundle_version") != BUNDLE_VERSION:
        errors.append("unsupported or missing bundle_version")
    case = bundle.get("case")
    if not isinstance(case, dict) or not isinstance(case.get("case_id"), str) or not case["case_id"]:
        errors.append("missing case.case_id")
    for field in ("events", "evidence", "checkpoints", "public_keys"):
        if not isinstance(bundle.get(field), list):
            errors.append(f"{field} must be a list")
    anchors = bundle.get("anchors")
    if not isinstance(anchors, dict) or not isinstance(anchors.get("records"), list):
        errors.append("anchors.records must be a list")
    return errors


def verify_chain(bundle: dict) -> dict:
    case_id = bundle["case"]["case_id"]
    key = case_key(case_id)
    prev = ZERO_HASH
    recomputed_heads: dict[int, str] = {}
    errors: list[str] = []
    seen_seqs: set[int] = set()
    for index, ev in enumerate(bundle.get("events", []), start=1):
        if not isinstance(ev, dict):
            errors.append(f"event #{index} is not an object")
            continue
        required = {"seq", "event_type", "payload", "salt", "commitment", "prev_hash", "entry_hash"}
        if not required <= set(ev):
            errors.append(f"event #{index} missing fields")
            continue
        seq = ev["seq"]
        if not isinstance(seq, int) or isinstance(seq, bool):
            errors.append(f"event #{index} has invalid seq")
            continue
        if seq in seen_seqs:
            errors.append(f"duplicate event sequence {seq}")
        seen_seqs.add(seq)
        if seq != index:
            errors.append(f"sequence discontinuity: expected {index}, got {seq}")
        try:
            recomputed_commitment = commitment(ev["salt"], ev["payload"])
            recomputed = entry_hash(key, prev, seq, recomputed_commitment)
        except Exception as exc:
            errors.append(f"event {seq} could not be hashed: {type(exc).__name__}")
            prev = ev.get("entry_hash", "")
            continue
        if recomputed_commitment != ev["commitment"]:
            errors.append(f"event {seq} commitment mismatch")
        if ev["prev_hash"] != prev:
            errors.append(f"event {seq} previous-hash link broken")
        if recomputed != ev["entry_hash"]:
            errors.append(f"event {seq} entry hash mismatch")
        if ev["payload"].get("type") != ev["event_type"]:
            errors.append(f"event {seq} type does not match payload")
        recomputed_heads[seq] = recomputed
        prev = recomputed

    if not bundle.get("events"):
        return {"status": STATUS_UNVERIFIED, "reason": "no_events", "errors": errors,
                "heads": recomputed_heads}

    # Evidence items and evidence_sealed events must be a one-to-one, field-consistent match.
    evidence_items = bundle.get("evidence", [])
    evidence_by_id: dict[str, dict] = {}
    duplicate_ids: set[str] = set()
    for e in evidence_items:
        if not isinstance(e, dict):
            errors.append("malformed evidence entry in bundle")
            continue
        eid = e.get("evidence_id")
        if not isinstance(eid, str) or not eid:
            errors.append("evidence entry without evidence_id")
            continue
        if eid in evidence_by_id:
            duplicate_ids.add(eid)
            errors.append(f"duplicate evidence item {eid}")
        evidence_by_id[eid] = e
    sealed_ids: set[str] = set()
    for ev in bundle.get("events", []):
        if not isinstance(ev, dict) or ev.get("event_type") != "evidence_sealed":
            continue
        data = (ev.get("payload") or {}).get("data") or {}
        eid = data.get("evidence_id")
        if not isinstance(eid, str) or not eid:
            errors.append(f"evidence_sealed event {ev.get('seq')} has no evidence_id")
            continue
        if eid in sealed_ids:
            errors.append(f"duplicate evidence_sealed event for evidence {eid}")
        sealed_ids.add(eid)
        item = evidence_by_id.get(eid)
        if item is None:
            errors.append(f"evidence_sealed event {ev.get('seq')} references missing evidence")
            continue
        if item.get("sha256") != data.get("content_sha256"):
            errors.append(f"evidence {eid} fingerprint differs from audit event")
        for field in ("mime", "object_id", "vault_version", "encrypted"):
            if data.get(field) is not None and item.get(field) != data.get(field):
                errors.append(f"evidence {eid} {field} differs from audit event")
        env = item.get("envelope")
        if item.get("encrypted"):
            if not isinstance(env, dict):
                errors.append(f"evidence {eid} is marked encrypted without an envelope")
            else:
                if env.get("case_id") != case_id:
                    errors.append(f"evidence {eid} envelope case differs from bundle case")
                if env.get("evidence_id") is not None and env.get("evidence_id") != eid:
                    errors.append(f"evidence {eid} envelope evidence id mismatch")
                if data.get("object_id") is not None and env.get("object_id") != data.get("object_id"):
                    errors.append(f"evidence {eid} envelope object id mismatch")
                if data.get("mime") is not None and env.get("mime") != data.get("mime"):
                    errors.append(f"evidence {eid} envelope mime mismatch")
                if data.get("vault_version") is not None \
                        and env.get("version") != data.get("vault_version"):
                    errors.append(f"evidence {eid} envelope version mismatch")
        if item.get("encrypted") and data.get("size") is not None and "ciphertext_b64" in item:
            try:
                ct_len = len(base64.b64decode(item["ciphertext_b64"]))
                if ct_len != data.get("size"):
                    errors.append(f"evidence {eid} ciphertext length differs from audit event")
            except Exception:
                errors.append(f"evidence {eid} has invalid ciphertext encoding")
    for eid in evidence_by_id:
        if eid not in sealed_ids:
            errors.append(f"evidence {eid} has no evidence_sealed audit event")
    return {"status": STATUS_FAILED if errors else STATUS_VERIFIED, "errors": errors,
            "heads": recomputed_heads, "event_count": len(bundle.get("events", []))}


def verify_evidence(bundle: dict, heads: dict[int, str]) -> dict:
    case_id = bundle["case"]["case_id"]
    results = []
    errors: list[str] = []
    unverified = []
    seen: set[str] = set()
    for item in bundle.get("evidence", []):
        if not isinstance(item, dict):
            results.append({"ok": False, "error": "malformed_evidence_entry"})
            continue
        eid = item.get("evidence_id")
        entry = {"evidence_id": eid, "ok": True}
        if eid in seen:
            entry.update(ok=False, status=STATUS_FAILED, detail="duplicate_evidence_id")
            errors.append(f"evidence {eid}: duplicate evidence id")
            results.append(entry)
            continue
        seen.add(eid)
        raw = item.get("ciphertext_b64")
        if raw is None:
            entry["ok"] = False
            entry["status"] = STATUS_UNVERIFIED
            entry["detail"] = "ciphertext_not_included"
            unverified.append(eid)
            results.append(entry)
            continue
        try:
            ciphertext = base64.b64decode(raw)
        except Exception:
            entry.update(ok=False, status=STATUS_FAILED, detail="invalid_ciphertext_encoding")
            errors.append(f"evidence {eid}: invalid ciphertext encoding")
            results.append(entry)
            continue
        digest = hashlib.sha256(ciphertext).hexdigest()
        if digest != item.get("sha256"):
            entry.update(ok=False, status=STATUS_FAILED, detail="fingerprint_mismatch")
            errors.append(f"evidence {eid}: stored ciphertext does not match recorded SHA-256")
        if "ciphertext_sha256" in item and item["ciphertext_sha256"] != digest:
            entry.update(ok=False, status=STATUS_FAILED, detail="bundle_fingerprint_inconsistent")
            errors.append(f"evidence {eid}: bundle ciphertext fingerprint inconsistent")
        if item.get("encrypted"):
            try:
                validated = validate_envelope(item.get("envelope"), case_id=case_id, ciphertext=ciphertext)
                if validated.evidence_id and validated.evidence_id != eid:
                    entry.update(ok=False, status=STATUS_FAILED, envelope_ok=False,
                                 detail="envelope_evidence_id_mismatch")
                    errors.append(f"evidence {eid}: envelope evidence id mismatch")
                else:
                    entry["envelope_ok"] = True
            except EnvelopeError as exc:
                entry.update(ok=False, status=STATUS_FAILED, envelope_ok=False,
                             detail=f"envelope_{exc.code}")
                errors.append(f"evidence {eid}: envelope rejected ({exc.code})")
        results.append(entry)
    if errors:
        status = STATUS_FAILED
    elif unverified:
        status = STATUS_UNVERIFIED
    elif not results:
        status = STATUS_VERIFIED  # no evidence in this case; nothing to verify
    else:
        status = STATUS_VERIFIED
    return {"status": status, "items": results, "errors": errors}


def verify_checkpoints(bundle: dict, heads: dict[int, str], trusted: dict[str, TrustedKey],
                       trusted_source: str) -> dict:
    checkpoints = bundle.get("checkpoints", [])
    results = []
    errors: list[str] = []
    unverified = []
    for cp in checkpoints:
        check = verify_checkpoint(cp, trusted)
        ok = check.status == "verified"
        detail = check.reason
        if check.status == "failed":
            # Proven cryptographic/metadata failure is FAILED even for bundle-supplied keys.
            errors.append(f"checkpoint seq {check.seq}: {check.reason}")
            results.append({"seq": check.seq, "key_id": check.key_id, "status": "failed",
                            "detail": detail})
            continue
        if trusted_source == "bundle":
            # Public keys carried inside the bundle are not pinned to an independent trust anchor, so a
            # signature that checks out only against them is never accepted as verified.
            ok = False
            detail = "untrusted_key_source"
            unverified.append(f"checkpoint seq {check.seq}: {detail}")
            results.append({"seq": check.seq, "key_id": check.key_id, "status": "unverified",
                            "detail": detail})
            continue
        if ok:
            head = heads.get(check.seq)
            if head is None:
                ok, detail = False, "checkpoint_sequence_not_in_bundle"
                errors.append(f"checkpoint seq {check.seq}: not in bundle event chain")
            elif cp.get("head") != head:
                ok, detail = False, "checkpoint_head_mismatch"
                errors.append(f"checkpoint seq {check.seq}: head does not match recomputed chain")
            elif cp.get("case_id") != bundle["case"]["case_id"]:
                ok, detail = False, "checkpoint_case_mismatch"
                errors.append(f"checkpoint seq {check.seq}: wrong case")
        elif check.status == "unverified":
            unverified.append(f"checkpoint seq {check.seq}: {detail}")
        results.append({"seq": check.seq, "key_id": check.key_id,
                        "status": "verified" if ok else ("failed" if check.status == "failed" else "unverified"),
                        "detail": detail})
    if errors:
        status = STATUS_FAILED
    elif not checkpoints or unverified:
        status = STATUS_UNVERIFIED
    else:
        status = STATUS_VERIFIED
    return {"status": status, "items": results, "errors": errors, "unverified": unverified}


def _hexstr(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    text = str(value or "")
    return text.lower()


def _verify_anchored_event(receipt: dict, expected_address: str, case_key_hex: str, seq: int,
                           head: str) -> tuple[bool, str | None]:
    """Require an Anchored(caseKey, seq, head, index) log from the configured contract."""
    logs = receipt.get("logs") if isinstance(receipt, dict) else None
    if not isinstance(logs, list):
        return False, "missing Anchored event"
    key_topic = "0x" + from_hex(case_key_hex).hex()
    seq_topic = "0x" + int(seq).to_bytes(32, "big").hex()
    saw_contract_event = False
    for log in logs:
        try:
            log = dict(log)
            addr = _hexstr(log.get("address"))
            topics = [_hexstr(t) for t in (log.get("topics") or [])]
            data = _hexstr(log.get("data"))
        except Exception:
            continue
        if addr != expected_address.lower() or not topics or topics[0] != ANCHORED_TOPIC.lower():
            continue
        saw_contract_event = True
        if len(topics) < 3:
            continue
        if topics[1] != key_topic.lower() or topics[2] != seq_topic.lower():
            continue
        if len(data) < 2 + 128:
            continue
        event_head = "0x" + data[2:66]
        if event_head.lower() != str(head).lower():
            continue
        return True, None
    if saw_contract_event:
        return False, "Anchored event parameters do not match expected case/seq/head"
    return False, "missing Anchored event"


def verify_anchors(bundle: dict, heads: dict[int, str], *, rpc_url: str | None = None,
                   registry_address: str | None = None,
                   expected_chain_id: int | None = POLYGON_AMOY_CHAIN_ID) -> dict:
    anchors = bundle.get("anchors", {})
    mode = anchors.get("mode")
    records = anchors.get("records", [])
    errors: list[str] = []
    checks = []
    for rec in records:
        seq, head = rec.get("seq"), rec.get("head")
        ok = heads.get(seq) == head
        tx = rec.get("tx_hash") or ""
        tx_shape_ok = isinstance(tx, str) and len(tx) == 66 and tx.startswith("0x") and all(
            c in "0123456789abcdefABCDEF" for c in tx[2:])
        if not ok:
            errors.append(f"anchor seq {seq}: head does not match local chain")
        if rec.get("external") and not tx_shape_ok:
            errors.append(f"anchor seq {seq}: invalid transaction hash reference")
        checks.append({"seq": seq, "head_matches": ok, "tx_reference_valid": tx_shape_ok})
    if errors:
        return {"status": STATUS_FAILED, "records": checks, "errors": errors}
    if mode == "offline_test_chain":
        return {"status": STATUS_NOT_ANCHORED, "detail": "offline test chain: no independent blockchain anchor",
                "records": checks, "errors": errors}
    if mode != "polygon_amoy":
        return {"status": STATUS_UNVERIFIED, "detail": "unknown anchor mode", "records": checks,
                "errors": errors}
    if not records:
        return {"status": STATUS_NOT_ANCHORED, "detail": "no blockchain anchors present",
                "records": checks, "errors": errors}
    if not rpc_url or not registry_address:
        # A registry address claimed inside the bundle is never used as the verification authority.
        return {"status": STATUS_UNVERIFIED, "detail": "rpc_url_or_registry_not_configured",
                "records": checks, "errors": errors}
    bundle_registry = anchors.get("registry_address")
    if bundle_registry and str(bundle_registry).lower() != str(registry_address).lower():
        return {"status": STATUS_FAILED, "records": checks,
                "errors": ["bundle registry address does not match configured contract"]}
    if anchors.get("network") not in (None, "polygon-amoy"):
        return {"status": STATUS_FAILED, "records": checks,
                "errors": [f"unexpected network {anchors.get('network')!r}"]}
    if not isinstance(expected_chain_id, int):
        return {"status": STATUS_UNVERIFIED, "detail": "expected_chain_id_not_configured",
                "records": checks, "errors": errors}
    try:
        from web3 import Web3
        from app.chain.registry import REGISTRY_ABI
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 15}))
        if not w3.is_connected():
            return {"status": STATUS_UNVERIFIED, "detail": "rpc_unreachable", "records": checks,
                    "errors": errors}
        try:
            chain_id = w3.eth.chain_id
        except Exception:
            return {"status": STATUS_UNVERIFIED, "detail": "rpc_chain_id_unavailable",
                    "records": checks, "errors": errors}
        if chain_id != expected_chain_id:
            return {"status": STATUS_FAILED, "records": checks,
                    "errors": [f"wrong chain id: expected {expected_chain_id}, got {chain_id}"]}
        address = Web3.to_checksum_address(registry_address)
        contract = w3.eth.contract(address=address, abi=REGISTRY_ABI)
        key = from_hex(case_key(bundle["case"]["case_id"]))
        count = contract.functions.anchorCount(key).call()
        onchain = []
        for i in range(count):
            head, seq, _ts = contract.functions.getAnchor(key, i).call()
            onchain.append((int(seq), "0x" + bytes(head).hex()))
        rpc_failed = False
        for rec in records:
            if not rec.get("external"):
                continue
            match = next((o for o in onchain if o[0] == rec.get("seq")), None)
            if match is None:
                errors.append(f"anchor seq {rec.get('seq')}: missing on-chain anchor")
            elif match[1].lower() != str(rec.get("head")).lower():
                errors.append(f"anchor seq {rec.get('seq')}: on-chain head mismatch")
            tx = rec.get("tx_hash")
            if not tx:
                continue
            try:
                receipt = w3.eth.get_transaction_receipt(tx)
            except Exception:
                rpc_failed = True
                break
            if receipt is None:
                errors.append(f"anchor seq {rec.get('seq')}: transaction receipt not found")
                continue
            if int(receipt.get("status", 0)) != 1:
                errors.append(f"anchor seq {rec.get('seq')}: transaction failed (status != 1)")
            to_addr = receipt.get("to")
            if not to_addr or str(to_addr).lower() != address.lower():
                errors.append(f"anchor seq {rec.get('seq')}: transaction targeted wrong contract")
            ok_log, log_error = _verify_anchored_event(
                receipt, address, case_key(bundle["case"]["case_id"]), int(rec.get("seq") or 0),
                str(rec.get("head") or ""))
            if not ok_log:
                errors.append(f"anchor seq {rec.get('seq')}: {log_error}")
        if rpc_failed:
            return {"status": STATUS_UNVERIFIED, "detail": "blockchain_verification_unavailable",
                    "records": checks, "errors": errors}
        if errors:
            return {"status": STATUS_FAILED, "records": checks, "errors": errors}
        return {"status": STATUS_VERIFIED, "records": checks, "onchain_count": count, "errors": []}
    except Exception:
        return {"status": STATUS_UNVERIFIED, "detail": "blockchain_verification_unavailable",
                "records": checks, "errors": errors}


def verify_bundle(bundle: dict, *, trusted_keys: dict[str, TrustedKey] | None = None,
                  trusted_source: str = "provided", rpc_url: str | None = None,
                  registry_address: str | None = None,
                  expected_chain_id: int | None = POLYGON_AMOY_CHAIN_ID) -> dict:
    schema_errors = _validate_schema(bundle)
    if schema_errors:
        return {"status": STATUS_FAILED, "schema_errors": schema_errors}
    trusted = dict(trusted_keys or {})
    if not trusted:
        # Bundle-supplied public keys are not pinned; checkpoints cannot reach VERIFIED from them.
        trusted = {k["key_id"]: TrustedKey(k["key_id"], k["public_key_pem"],
                                           k.get("algorithm", "Ed25519"), k.get("status", "active"))
                   for k in bundle.get("public_keys", [])
                   if isinstance(k, dict) and isinstance(k.get("key_id"), str)
                   and isinstance(k.get("public_key_pem"), str)}
        trusted_source = "bundle"
    chain = verify_chain(bundle)
    evidence = verify_evidence(bundle, chain.get("heads", {}))
    checkpoints = verify_checkpoints(bundle, chain.get("heads", {}), trusted, trusted_source)
    anchors = verify_anchors(bundle, chain.get("heads", {}), rpc_url=rpc_url,
                             registry_address=registry_address, expected_chain_id=expected_chain_id)
    components = {"audit_chain": chain["status"], "evidence": evidence["status"],
                  "checkpoints": checkpoints["status"], "blockchain_anchors": anchors["status"]}
    if STATUS_FAILED in components.values():
        overall = STATUS_FAILED
    elif components["audit_chain"] != STATUS_VERIFIED:
        overall = STATUS_UNVERIFIED
    elif evidence["status"] == STATUS_UNVERIFIED:
        overall = STATUS_UNVERIFIED
    elif checkpoints["status"] != STATUS_VERIFIED:
        overall = STATUS_UNVERIFIED
    elif anchors["status"] == STATUS_NOT_ANCHORED:
        overall = STATUS_NOT_ANCHORED
    elif anchors["status"] == STATUS_UNVERIFIED:
        overall = STATUS_PARTIAL
    else:
        overall = STATUS_VERIFIED
    return {
        "status": overall,
        "case_id": bundle["case"]["case_id"],
        "components": components,
        "audit_chain": chain,
        "evidence": evidence,
        "checkpoints": checkpoints,
        "blockchain_anchors": anchors,
        "notes": [
            "Local status computed independently from bundle contents; application-reported status is ignored.",
            "A matching hash shows bytes match a recorded digest, not who created the evidence.",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.tools.verify_audit",
                                     description="Independently verify an INCOGNITO verification bundle")
    parser.add_argument("--bundle", required=True, help="path to exported verification bundle JSON")
    parser.add_argument("--trusted-keys", help="JSON file of trusted audit checkpoint public keys")
    parser.add_argument("--rpc-url", help="Polygon Amoy RPC URL for on-chain anchor verification")
    parser.add_argument("--registry-address", help="Operator-configured CaseAuditRegistry contract address")
    parser.add_argument("--chain-id", type=int, default=POLYGON_AMOY_CHAIN_ID,
                        help="Expected chain id from trusted operator configuration (default 80002)")
    parser.add_argument("--json", action="store_true", help="print the full JSON report")
    args = parser.parse_args(argv)
    try:
        bundle = json.loads(Path(args.bundle).read_text(encoding="utf-8"))
    except Exception as exc:
        print(json.dumps({"status": STATUS_FAILED, "error": f"could not read bundle: {type(exc).__name__}"}))
        return 1
    try:
        trusted = load_trusted_keys(args.trusted_keys) if args.trusted_keys else None
    except Exception as exc:
        print(json.dumps({"status": STATUS_FAILED, "error": f"could not read trusted keys: {exc}"}))
        return 1
    report = verify_bundle(bundle, trusted_keys=trusted,
                           trusted_source="provided" if trusted else "bundle",
                           rpc_url=args.rpc_url, registry_address=args.registry_address,
                           expected_chain_id=args.chain_id)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"Verification status: {report['status']}")
        if "components" in report:
            for name, status in report["components"].items():
                print(f"  {name}: {status}")
        for key in ("schema_errors", "error"):
            if report.get(key):
                print(f"  {key}: {report[key]}")
    if report["status"] == STATUS_VERIFIED:
        return 0
    if report["status"] in (STATUS_NOT_ANCHORED, STATUS_PARTIAL):
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
