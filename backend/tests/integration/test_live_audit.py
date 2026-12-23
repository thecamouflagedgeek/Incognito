"""Genuine live-Supabase audit append, chain-fork and anchor tests.

Only marked ZZTEST reports/events are written. No UPDATE/DELETE/TRUNCATE is
attempted here; destructive audit-guard tests require separate approval.
"""
from __future__ import annotations

import hashlib

import pytest

from app.chain.audit_log import AuditLog
from app.chain.audit_repo import AnchorRecord
from app.core.supabase_audit import SupabaseAuditRepository
from app.core.supabase_repo import PersistenceError, report_row_id
from tests.integration.live_support import LiveContext, make_test_case, readonly_connection


def _fake_hash(byte: str) -> str:
    return "0x" + byte * 32


def _uuid_text(value) -> str:
    if isinstance(value, list):
        assert len(value) == 1
        value = value[0]
    if isinstance(value, dict):
        assert len(value) == 1
        value = next(iter(value.values()))
    return str(value).strip('"')


def _audit_rows(live: LiveContext, report_id: str) -> list[dict]:
    return (live.client.table("audit_events")
            .select("id,report_id,event_type,actor_role,metadata,previous_hash,event_hash,blockchain_tx_hash")
            .eq("report_id", report_id).execute().data or [])


def test_live_audit_append_idempotency_chain_fork_guard_and_anchor(live: LiveContext):
    case_id = live.report_marker("audit-rpt")
    rid = report_row_id(case_id)
    live.artifacts.record_report(case_id)
    live.repo.save_report(make_test_case(case_id, f"ZZTEST audit body {live.config.run_id}"))
    live.artifacts.record_row("reports", rid, public_reference=case_id)

    audit_repo = SupabaseAuditRepository(live.repo, {rid: case_id}, real_chain=False)
    audit = AuditLog(audit_repo)
    first = audit.record(case_id, "complaint_submitted", {
        "content_sha256": hashlib.sha256(b"ZZTEST audit").hexdigest(),
        "nullifier": f"zztest-{live.config.run_id}-audit-nullifier",
        "proof_tx": "0x" + "1" * 64,
    })
    second = audit.record(case_id, "case_classified", {"category": "Bullying"})

    rows = _audit_rows(live, rid)
    for row in rows:
        live.artifacts.record_audit_event(row["id"], rid, row["event_type"], row["event_hash"],
                                          (row.get("metadata") or {}).get("seq"))
    assert len(rows) == 2
    by_hash = {r["event_hash"]: r for r in rows}
    assert set(by_hash) == {first.entry_hash, second.entry_hash}
    row1, row2 = by_hash[first.entry_hash], by_hash[second.entry_hash]
    assert int(row1["metadata"]["seq"]) == 1
    assert row1["previous_hash"] == "0x" + "00" * 32
    assert int(row2["metadata"]["seq"]) == 2
    assert row2["previous_hash"] == first.entry_hash
    for event, row in ((first, row1), (second, row2)):
        assert row["event_type"] == event.event_type
        assert row["actor_role"] == "system"
        assert row["metadata"]["salt"] == event.salt
        assert row["metadata"]["commitment"] == event.commitment

    # Retrying the exact same event returns the stored row id and inserts nothing.
    returned = live.repo._rpc("append_audit_event", {
        "p_report_id": rid,
        "p_event_type": row1["event_type"],
        "p_actor_role": row1["actor_role"],
        "p_metadata": row1["metadata"],
        "p_previous_hash": row1["previous_hash"],
        "p_event_hash": row1["event_hash"],
        "p_blockchain_tx_hash": None,
    }, "idempotent audit retry")
    assert _uuid_text(returned) == str(row1["id"])
    assert len(_audit_rows(live, rid)) == 2

    # A fork (valid next seq but stale previous hash) is rejected and adds no row.
    with pytest.raises(PersistenceError):
        live.repo._rpc("append_audit_event", {
            "p_report_id": rid,
            "p_event_type": "status_changed",
            "p_actor_role": "system",
            "p_metadata": {"seq": 3, "salt": "zztest", "commitment": "zztest", "envelope": {}},
            "p_previous_hash": first.entry_hash,
            "p_event_hash": _fake_hash("a"),
            "p_blockchain_tx_hash": None,
        }, "audit chain-fork probe")
    # A sequence jump with the correct head hash is rejected too.
    with pytest.raises(PersistenceError):
        live.repo._rpc("append_audit_event", {
            "p_report_id": rid,
            "p_event_type": "status_changed",
            "p_actor_role": "system",
            "p_metadata": {"seq": 4, "salt": "zztest", "commitment": "zztest", "envelope": {}},
            "p_previous_hash": second.entry_hash,
            "p_event_hash": _fake_hash("b"),
            "p_blockchain_tx_hash": None,
        }, "audit sequence-gap probe")
    assert len(_audit_rows(live, rid)) == 2
    live.artifacts.note(
        f"audit chain-fork/sequence-gap probes rejected for report {rid}; no rows added"
    )

    # Offline anchors are their own append-only rows and never claim a real tx hash.
    anchor = AnchorRecord(case_id, second.seq, second.entry_hash, _fake_hash("c"), 424242)
    audit_repo.save_anchor(anchor)
    rows = _audit_rows(live, rid)
    for row in rows:
        live.artifacts.record_audit_event(row["id"], rid, row["event_type"], row["event_hash"],
                                          (row.get("metadata") or {}).get("seq"))
    assert len(rows) == 3
    anchor_row = next(r for r in rows if r["event_type"] == "chain_anchor")
    assert anchor_row["blockchain_tx_hash"] is None
    assert anchor_row["event_hash"] == second.entry_hash
    assert anchor_row["previous_hash"] == second.entry_hash
    assert int(anchor_row["metadata"]["seq"]) == second.seq
    assert anchor_row["metadata"]["block_number"] == 424242

    reloaded = SupabaseAuditRepository(live.repo, {rid: case_id}, real_chain=False)
    assert [e.entry_hash for e in reloaded.events(case_id)] == [first.entry_hash, second.entry_hash]
    assert [e.prev_hash for e in reloaded.events(case_id)] == [
        "0x" + "00" * 32, first.entry_hash]
    assert [a.seq for a in reloaded.anchors(case_id)] == [second.seq]
    assert reloaded.anchors(case_id)[0].head == second.entry_hash
    assert reloaded.unanchored_heads() == []


def test_live_audit_function_uses_existing_hashtextextended(live: LiveContext):
    """Regression check for the live 0053 drift (hashtexttextended does not exist).

    Existing applied migration files must not be edited; a later migration (0056)
    must replace this function. Before that fix this assertion fails.
    """
    with readonly_connection() as conn:
        row = conn.execute(
            "select pg_get_functiondef("
            "'public.append_audit_event(uuid,text,text,jsonb,text,text,text)'::regprocedure)"
        ).fetchone()
    definition = str(row[0])
    assert "hashtextextended(" in definition
    assert "hashtexttextended(" not in definition
