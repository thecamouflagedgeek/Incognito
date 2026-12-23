"""CHAIN_MODE=live with Supabase must keep the audit log in the canonical tables."""
from app.chain.audit_log import AuditLog
from app.chain.audit_repo import AnchorRecord
from app.core.supabase_audit import SupabaseAuditRepository
from app.core.supabase_repo import SupabaseRepository, report_row_id
from tests.stub.fake_supabase import FakeSupabase


def _repo(db):
    return SupabaseRepository(db, b"0" * 32)


def _db(*case_ids):
    db = FakeSupabase()
    for case_id in case_ids:
        db.rows["reports"].append({"id": report_row_id(case_id)})
    return db


def _record(audit, case_id):
    return AuditLog(audit).record(case_id, "inbox_message", {"message_id": "M-1", "direction": "in"})


def test_case_filed_after_startup_is_queued_for_anchoring():
    audit = SupabaseAuditRepository(_repo(_db("INC-NEW")), {}, real_chain=True)
    event = _record(audit, "INC-NEW")
    assert audit.unanchored_heads() == [("INC-NEW", 1, event.entry_hash)]


def test_old_test_chain_cases_are_not_anchored_on_the_real_chain():
    db = _db("INC-OLD", "INC-NEVER-ANCHORED")
    old = SupabaseAuditRepository(_repo(db), {})
    event = _record(old, "INC-OLD")
    old.save_anchor(AnchorRecord("INC-OLD", 1, event.entry_hash, "", 0))
    _record(SupabaseAuditRepository(_repo(db), {}), "INC-NEVER-ANCHORED")
    ids = {report_row_id(c): c for c in ("INC-OLD", "INC-NEVER-ANCHORED")}
    live = SupabaseAuditRepository(_repo(db), ids, real_chain=True)
    _record(live, "INC-OLD")
    assert live.unanchored_heads() == []


def test_really_anchored_case_is_still_followed_after_restart():
    db = _db("INC-LIVE")
    first = SupabaseAuditRepository(_repo(db), {}, real_chain=True)
    event = _record(first, "INC-LIVE")
    first.save_anchor(AnchorRecord("INC-LIVE", 1, event.entry_hash, "0x" + "ab" * 32, 5))
    again = SupabaseAuditRepository(_repo(db), {report_row_id("INC-LIVE"): "INC-LIVE"}, real_chain=True)
    newer = _record(again, "INC-LIVE")
    assert again.unanchored_heads() == [("INC-LIVE", 2, newer.entry_hash)]


def test_live_mode_uses_the_supabase_audit_log(monkeypatch):
    from types import SimpleNamespace

    from app.stub import chain

    for name in ("make_w3", "TxSender", "SemaphoreClient", "RegistryClient", "PostgresZkRepository"):
        monkeypatch.setattr(chain, name, lambda *a, **k: object())
    settings = SimpleNamespace(database_url="postgresql://unused", group_id=1, rpc_url="", relayer_private_key="",
                               min_priority_gwei=0, semaphore_address="", registry_address="",
                               explorer_tx_url="")
    store = SimpleNamespace(supabase=_repo(FakeSupabase()), persistence_down=None, persistence_problems=[],
                            cases={}, complaint_bytes=None, evidence_bytes=None, message_bytes=None)
    services = chain.build_stub_services(settings, store, offline=False)
    assert isinstance(services.audit._repo, SupabaseAuditRepository)
