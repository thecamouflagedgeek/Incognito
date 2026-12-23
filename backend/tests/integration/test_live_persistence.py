"""Genuine live-Supabase persistence/atomicity tests (reports, workflow, evidence,
messages, challenges, invitations, correlations and Storage).

All rows are keyed by ZZTEST-<run_id>-... reports and zztest-<run_id>-... ids and
recorded in .test-artifacts-<run_id>.json. Nothing is cleaned up automatically.
"""
from __future__ import annotations

import hashlib
import secrets

import pytest

from app.core.supabase_repo import (
    PersistenceError,
    ordered_pair,
    report_row_id,
    row_id,
)
from app.stub.store import ChallengeRec, Invitation, Message, now, token_hash
from tests.integration.live_support import LiveContext, make_test_case


def _select_one(live: LiveContext, table: str, col: str, value) -> dict:
    rows = live.client.table(table).select("*").eq(col, value).execute().data or []
    assert len(rows) == 1, f"expected one row in {table} for {col}={value!r}, got {len(rows)}"
    return rows[0]


def test_report_and_workflow_save_is_marked_atomic_and_reloadable(live: LiveContext):
    case_id = live.report_marker("rpt-atomic")
    rid = report_row_id(case_id)
    description = f"ZZTEST encrypted description {live.config.run_id}"
    case = make_test_case(case_id, description)
    live.artifacts.record_report(case_id)
    live.artifacts.record_row("report_workflow", rid, public_reference=case_id)

    live.repo.save_report(case)

    report = _select_one(live, "reports", "public_reference", case_id)
    assert report["id"] == rid
    assert report["status"] == "triage"
    assert description not in report["description_ciphertext"]
    assert case.payload["title"] not in report["summary_ciphertext"]
    workflow = _select_one(live, "report_workflow", "report_id", rid)
    assert workflow["lifecycle_stage"] == "committee_assigned"
    assert workflow["token_hash"] == case.token_hash
    assert description not in workflow["state_ciphertext"]
    live.artifacts.record_row("reports", rid, public_reference=case_id)

    loaded = live.repo.load()
    restored = next(r for r in loaded.reports if r["case_id"] == case_id)
    assert restored["raw_payload"] == case.raw_payload
    assert restored["token_hash"] == case.token_hash
    assert restored["status"] == "committee_assigned"
    assert restored["committee"] == ["usr_marcus", "usr_david"]
    assert restored["severity"] == case.severity

    # A failing workflow insert must roll back the preceding reports insert in one transaction.
    fail_ref = live.report_marker("rpt-atomic-fail")
    fail_rid = report_row_id(fail_ref)
    params = {
        "p_report_id": fail_rid,
        "p_public_reference": fail_ref,
        "p_category": "Bullying",
        "p_summary_ciphertext": live.repo._enc("ZZTEST summary", "report", fail_rid, "summary"),
        "p_description_ciphertext": live.repo._enc("ZZTEST description", "report", fail_rid, "description"),
        "p_severity": "medium",
        "p_status": "submitted",
        "p_lifecycle_stage": "not_a_valid_stage",
        "p_token_hash": "a" * 64,
        "p_state_ciphertext": live.repo._enc_json({}, "workflow", fail_rid, "state"),
    }
    with pytest.raises(PersistenceError):
        live.repo._rpc("save_report_atomic", params, "atomic rollback probe")
    assert not (live.client.table("reports").select("id")
                .eq("public_reference", fail_ref).execute().data or [])
    assert not (live.client.table("report_workflow").select("report_id")
                .eq("report_id", fail_rid).execute().data or [])
    live.artifacts.note(
        f"atomic rollback probe attempted reference {fail_ref} and rolled back cleanly; no rows persisted"
    )


def test_persistence_evidence_messages_challenge_invitation_correlation_roundtrip(live: LiveContext):
    case_a = live.report_marker("rpt-related-a")
    case_b = live.report_marker("rpt-related-b")
    rid_a, rid_b = report_row_id(case_a), report_row_id(case_b)
    live.artifacts.record_report(case_a)
    live.artifacts.record_report(case_b)
    live.artifacts.record_row("report_workflow", rid_a, public_reference=case_a)
    live.artifacts.record_row("report_workflow", rid_b, public_reference=case_b)
    live.repo.save_report(make_test_case(case_a, f"ZZTEST persistence body a {live.config.run_id}"))
    live.repo.save_report(make_test_case(case_b, f"ZZTEST persistence body b {live.config.run_id}"))
    live.artifacts.record_row("reports", rid_a, public_reference=case_a)
    live.artifacts.record_row("reports", rid_b, public_reference=case_b)

    ev_id = f"zztest-{live.config.run_id}-evd-a"
    ev_content = f"ZZTEST evidence bytes {live.config.run_id}".encode()
    ev_sha = hashlib.sha256(ev_content).hexdigest()
    ev_path = f"reports/{rid_a}/{ev_id}"
    live.artifacts.record_storage_object(live.config.bucket, ev_path)
    live.artifacts.record_row("evidence_items", row_id("evidence", ev_id), public_reference=case_a)
    assert live.repo.save_evidence(case_a, ev_id, "text/plain", len(ev_content), ev_sha, ev_content) == ev_path
    ev_row = _select_one(live, "evidence_items", "id", row_id("evidence", ev_id))
    assert ev_row["report_id"] == rid_a and ev_row["storage_object_path"] == ev_path
    assert ev_row["sha256_hex"] == ev_sha and ev_row["mime_type"] == "text/plain"
    assert live.repo.evidence_content(case_a, ev_id) == ev_content
    raw_blob = live.client.storage.from_(live.config.bucket).download(ev_path)
    assert ev_content not in raw_blob  # Storage holds AES-GCM ciphertext, not plaintext.

    msg_id = f"zztest-{live.config.run_id}-msg-a"
    msg_id_row = row_id("message", msg_id)
    live.artifacts.record_row("investigation_messages", msg_id_row, public_reference=case_a)
    msg_text = f"ZZTEST message text {live.config.run_id}"
    live.repo.insert_message(case_a, Message(msg_id, "you", msg_text, now()))
    msg_row = _select_one(live, "investigation_messages", "id", msg_id_row)
    assert msg_row["report_id"] == rid_a and msg_row["sender_role"] == "reporter"
    assert msg_text not in msg_row["body_ciphertext"]

    ch_id = f"zztest-{live.config.run_id}-chl-a"
    ch_row_id = row_id("challenge", ch_id)
    live.artifacts.record_row("committee_challenges", ch_row_id, public_reference=case_a)
    challenge = ChallengeRec(
        ch_id, "usr_marcus", "Professional relationship",
        f"ZZTEST explanation detail {live.config.run_id}", "pending_review", "0x" + "2" * 64, now(),
    )
    live.repo.save_challenge(case_a, challenge)
    ch_row = _select_one(live, "committee_challenges", "id", ch_row_id)
    assert ch_row["status"] == "pending" and ch_row["decision_note_ciphertext"] is None
    assert challenge.reason not in ch_row["reason_ciphertext"]
    assert challenge.explanation not in ch_row["reason_ciphertext"]

    challenge.status = "upheld"
    challenge.reviewer_id = "usr_aris"
    challenge.rationale = f"ZZTEST rationale detail {live.config.run_id}"
    challenge.decided_at = now()
    live.repo.save_challenge(case_a, challenge, replaced=True)
    ch_row = _select_one(live, "committee_challenges", "id", ch_row_id)
    assert ch_row["status"] == "reassigned"
    assert ch_row["decision_note_ciphertext"] is not None
    assert challenge.rationale not in ch_row["decision_note_ciphertext"]

    inv_id = f"zztest-{live.config.run_id}-wit-a"
    inv_row_id = row_id("witness", inv_id)
    live.artifacts.record_row("witness_invitations", inv_row_id, public_reference=case_a)
    invitation = Invitation(
        inv_id, case_a, token_hash(secrets.token_urlsafe(16)), f"ZZTEST context {live.config.run_id}",
        response=None, alias=f"ZZTEST alias {live.config.run_id}", invited_at=now(),
    )
    live.repo.save_invitation(invitation)
    inv_row = _select_one(live, "witness_invitations", "id", inv_row_id)
    assert inv_row["status"] == "invited" and inv_row["report_id"] == rid_a
    assert invitation.context not in inv_row["witness_contact_ciphertext"]
    assert invitation.alias not in inv_row["witness_contact_ciphertext"]

    invitation.response = "accept"
    invitation.responded_at = now()
    live.repo.save_invitation(invitation)
    inv_row = _select_one(live, "witness_invitations", "id", inv_row_id)
    assert inv_row["status"] == "accepted" and inv_row["responded_at"] is not None

    lo, hi = ordered_pair(rid_a, rid_b)
    corr_id = row_id("correlation", f"{lo}:{hi}")
    live.artifacts.record_row("incident_correlations", corr_id, public_reference=f"{case_a},{case_b}")
    method = f"zztest_method_{live.config.run_id}"
    live.repo.save_correlation(case_a, case_b, 0.91, method)
    corr_row = _select_one(live, "incident_correlations", "id", corr_id)
    assert corr_row["report_id_a"] == lo and corr_row["report_id_b"] == hi
    assert abs(float(corr_row["similarity_score"]) - 0.91) < 1e-9
    assert corr_row["review_status"] == "pending"
    assert method not in corr_row["rationale_ciphertext"]

    loaded = live.repo.load()
    restored = next(r for r in loaded.reports if r["case_id"] == case_a)
    assert [e["evidence_id"] for e in loaded.evidence.get(case_a, [])] == [ev_id]
    assert loaded.evidence[case_a][0]["sha256"] == ev_sha
    assert [m["message_id"] for m in loaded.messages.get(case_a, [])] == [msg_id]
    assert loaded.messages[case_a][0]["text"] == msg_text
    assert [c["challenge_id"] for c in loaded.challenges.get(case_a, [])] == [ch_id]
    assert loaded.challenges[case_a][0]["status"] == "upheld"
    invs = [i for i in loaded.invitations if i["invitation_id"] == inv_id]
    assert len(invs) == 1 and invs[0]["response"] == "accept"
    assert restored["status"] == "committee_assigned"
