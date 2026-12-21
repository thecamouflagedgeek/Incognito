"""Silent Audit storage in the canonical audit_events table (an AuditRepository for app.chain).

The hash chain itself is unchanged (app.chain.audit_log builds every entry); this only stores it:
  event_type, actor_role, metadata{seq, salt, commitment, envelope}, previous_hash, event_hash, report_id.
The service role has no UPDATE on audit_events, so nothing is ever rewritten: an anchor is recorded as its own
append-only row (event_type 'chain_anchor', blockchain_tx_hash set) instead of updating the events it covers.

Concurrency: the persistent path never relies on a process-local lock for sequencing. Appends use a
database-side guarded insert (PostgreSQL function ``append_audit_event_guarded`` from migration
0061, which takes a per-case ``pg_advisory_xact_lock``, compares the current persisted head and
inserts in the same transaction). A unique index on (report_id, seq) backs it. On a conflict the
server rebuilds the event on the new head and retries. Verification reads the persisted rows, not
an in-memory mirror.
"""
from __future__ import annotations

import threading

from app.chain.audit_repo import AnchorRecord, AuditEvent, Builder
from app.core.supabase_repo import PersistenceError, report_row_id

ANCHOR_EVENT = "chain_anchor"
ZERO = "0x" + "00" * 32
_MAX_APPEND_RETRIES = 50
_EVENT_COLS = "report_id,event_type,metadata,previous_hash,event_hash,blockchain_tx_hash"


class SupabaseAuditRepository:
    def __init__(self, repo, case_ids: dict[str, str], real_chain: bool = False):
        """`repo`: SupabaseRepository; `case_ids`: report row id -> public reference for the reports loaded.
        `real_chain`: anchors come from the deployed registry. Otherwise (offline test chain) the
        anchor's transaction hash is never written to blockchain_tx_hash."""
        self._repo = repo
        self._real_chain = real_chain
        self._lock = threading.Lock()  # serializes local anchor bookkeeping only; not the chain authority
        self._case_ids = dict(case_ids)
        self.skipped = 0
        # Validate that existing rows can be loaded (reports missing report_id mappings are skipped).
        rows = repo._run(repo.client.table("audit_events").select(_EVENT_COLS), "load audit events")
        for r in rows:
            case_id = self._case_ids.get(r["report_id"])
            if case_id is None:
                continue
            try:
                self._row_to_event(case_id, r)
            except Exception:
                self.skipped += 1

    @staticmethod
    def _row_to_event(case_id: str, r: dict) -> AuditEvent | AnchorRecord:
        m = r["metadata"] or {}
        if r["event_type"] == ANCHOR_EVENT:
            return AnchorRecord(case_id, int(m["seq"]), r["event_hash"],
                                r.get("blockchain_tx_hash") or "", int(m.get("block_number") or 0))
        return AuditEvent(case_id, int(m["seq"]), r["event_type"], m["envelope"], m["salt"],
                          m["commitment"], r["previous_hash"], r["event_hash"])

    def _rows_for_case(self, case_id: str) -> list[dict]:
        rid = report_row_id(case_id)
        try:
            return self._repo._run(
                self._repo.client.table("audit_events").select(_EVENT_COLS).eq("report_id", rid),
                f"read audit events for {case_id}")
        except PersistenceError:
            raise
        except Exception as exc:
            raise PersistenceError("read audit events failed") from exc

    def _persisted_events(self, case_id: str) -> list[AuditEvent]:
        events = []
        for r in self._rows_for_case(case_id):
            if r["event_type"] == ANCHOR_EVENT:
                continue
            try:
                ev = self._row_to_event(case_id, r)
            except Exception:
                continue  # malformed row stays visible as a gap when verification runs
            if isinstance(ev, AuditEvent):
                events.append(ev)
        events.sort(key=lambda e: e.seq)
        return events

    def _persisted_anchors(self, case_id: str) -> list[AnchorRecord]:
        out = []
        for r in self._rows_for_case(case_id):
            if r["event_type"] != ANCHOR_EVENT:
                continue
            try:
                rec = self._row_to_event(case_id, r)
            except Exception:
                continue
            if isinstance(rec, AnchorRecord):
                out.append(rec)
        out.sort(key=lambda a: a.seq)
        return out

    def _guard_insert(self, row: dict, expected_seq: int, expected_prev: str) -> bool:
        params = {
            "p_report_id": row["report_id"], "p_event_type": row["event_type"],
            "p_actor_role": row["actor_role"], "p_metadata": row["metadata"],
            "p_previous_hash": row["previous_hash"], "p_event_hash": row["event_hash"],
            "p_expected_seq": expected_seq, "p_expected_prev": expected_prev,
            "p_blockchain_tx_hash": row.get("blockchain_tx_hash"),
        }
        if hasattr(self._repo.client, "rpc"):
            data = self._repo._run(
                self._repo.client.rpc("append_audit_event_guarded", params),
                f"append audit event {row['event_type']}")
            if data:
                first = data[0]
                if isinstance(first, dict):
                    return bool(first.get("ok", first.get("appended", False)))
                return bool(first)
            return False
        raise PersistenceError("atomic audit append requires the database RPC function (migration 0061)")

    def append(self, case_id: str, build: Builder) -> AuditEvent:
        for _ in range(_MAX_APPEND_RETRIES):
            events = self._persisted_events(case_id)
            seq, prev = (events[-1].seq + 1, events[-1].entry_hash) if events else (1, ZERO)
            event = build(seq, prev)
            row = {
                "report_id": report_row_id(case_id), "event_type": event.event_type,
                "actor_role": "system",
                "metadata": {"seq": event.seq, "salt": event.salt,
                             "commitment": event.commitment, "envelope": event.payload},
                "previous_hash": event.prev_hash, "event_hash": event.entry_hash,
            }
            if self._guard_insert(row, seq, prev):
                return event
        raise PersistenceError("could not append audit event: concurrent head change")

    def events(self, case_id: str) -> list[AuditEvent]:
        return self._persisted_events(case_id)

    def unanchored_heads(self) -> list[tuple[str, int, str]]:
        out = []
        for case_id in self._case_ids.values():
            try:
                events = self._persisted_events(case_id)
                anchors = self._persisted_anchors(case_id)
            except PersistenceError:
                continue
            anchored = max((a.seq for a in anchors), default=0)
            if events and events[-1].seq > anchored:
                out.append((case_id, events[-1].seq, events[-1].entry_hash))
        return out

    def save_anchor(self, rec: AnchorRecord) -> None:
        with self._lock:
            anchors = self._persisted_anchors(rec.case_id)
            if any(a.seq == rec.seq and a.head == rec.head for a in anchors):
                return  # idempotent anchor record
            self._repo._run(
                self._repo.client.table("audit_events").insert({
                    "report_id": report_row_id(rec.case_id), "event_type": ANCHOR_EVENT,
                    "actor_role": "system",
                    "metadata": {"seq": rec.seq, "block_number": rec.block_number,
                                 **({} if self._real_chain else {"offline_test_chain": True})},
                    "previous_hash": rec.head, "event_hash": rec.head,
                    "blockchain_tx_hash": (rec.tx_hash or None) if self._real_chain else None,
                }), "record audit anchor")

    def anchors(self, case_id: str) -> list[AnchorRecord]:
        return self._persisted_anchors(case_id)


class UnavailableAuditRepository:
    """Used when audit_events cannot be loaded. Reads are empty (verification then shows nothing, never a pass) and
    every append is refused, so no audit entry is ever kept only in memory while the database is unavailable."""

    def append(self, case_id, build):
        raise PersistenceError("audit log unavailable")

    def save_anchor(self, rec):
        raise PersistenceError("audit log unavailable")

    def events(self, case_id):
        return []

    def anchors(self, case_id):
        return []

    def unanchored_heads(self):
        return []


__all__ = ["SupabaseAuditRepository", "UnavailableAuditRepository", "PersistenceError", "ANCHOR_EVENT"]
