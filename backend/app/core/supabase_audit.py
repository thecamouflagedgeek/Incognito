"""Append-only audit storage in the canonical ``audit_events`` table.

Every event and anchor write uses the single protected ``append_audit_event`` RPC. PostgreSQL
serializes writes per report, validates sequence and previous hash against the persisted head, and
makes exact retries idempotent. Reads come from persisted rows so a process-local mirror cannot
hide concurrent writes or database tampering.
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
        """``case_ids`` maps report row UUIDs to application case IDs."""
        self._repo = repo
        self._real_chain = real_chain
        self._lock = threading.Lock()  # anchor bookkeeping only; PostgreSQL owns event sequencing
        self._case_ids = dict(case_ids)
        self.skipped = 0
        history, really_anchored = set(), set()
        rows = repo._run(repo.client.table("audit_events").select(_EVENT_COLS), "load audit events")
        for row in rows:
            case_id = self._case_ids.get(row["report_id"])
            if case_id is None:
                continue
            try:
                self._row_to_event(case_id, row)
            except Exception:
                self.skipped += 1
                continue
            history.add(case_id)
            if row["event_type"] == ANCHOR_EVENT and row.get("blockchain_tx_hash"):
                really_anchored.add(case_id)
        # On a real chain, never back-anchor history that was written without one (offline test
        # cases): it costs gas and adds permanent rows to records nobody asked to publish.
        self._never_anchor = history - really_anchored if real_chain else set()

    @staticmethod
    def _row_to_event(case_id: str, row: dict) -> AuditEvent | AnchorRecord:
        metadata = row["metadata"] or {}
        if row["event_type"] == ANCHOR_EVENT:
            return AnchorRecord(case_id, int(metadata["seq"]), row["event_hash"],
                                row.get("blockchain_tx_hash") or "", int(metadata.get("block_number") or 0))
        return AuditEvent(case_id, int(metadata["seq"]), row["event_type"], metadata["envelope"],
                          metadata["salt"], metadata["commitment"], row["previous_hash"], row["event_hash"])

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
        out = []
        for row in self._rows_for_case(case_id):
            if row["event_type"] == ANCHOR_EVENT:
                continue
            try:
                event = self._row_to_event(case_id, row)
            except Exception:
                continue
            if isinstance(event, AuditEvent):
                out.append(event)
        return sorted(out, key=lambda event: event.seq)

    def _persisted_anchors(self, case_id: str) -> list[AnchorRecord]:
        out = []
        for row in self._rows_for_case(case_id):
            if row["event_type"] != ANCHOR_EVENT:
                continue
            try:
                anchor = self._row_to_event(case_id, row)
            except Exception:
                continue
            if isinstance(anchor, AnchorRecord):
                out.append(anchor)
        return sorted(out, key=lambda anchor: anchor.seq)

    def _append_row(self, row: dict, what: str) -> None:
        self._repo._rpc("append_audit_event", {
            "p_report_id": row["report_id"],
            "p_event_type": row["event_type"],
            "p_actor_role": row["actor_role"],
            "p_metadata": row["metadata"],
            "p_previous_hash": row["previous_hash"],
            "p_event_hash": row["event_hash"],
            "p_blockchain_tx_hash": row.get("blockchain_tx_hash"),
        }, what)

    def append(self, case_id: str, build: Builder) -> AuditEvent:
        for _ in range(_MAX_APPEND_RETRIES):
            events = self._persisted_events(case_id)
            seq, prev = (events[-1].seq + 1, events[-1].entry_hash) if events else (1, ZERO)
            event = build(seq, prev)
            # Cases filed after startup must be picked up by the anchorer too.
            self._case_ids[report_row_id(case_id)] = case_id
            try:
                self._append_row({
                    "report_id": report_row_id(case_id), "event_type": event.event_type,
                    "actor_role": "system",
                    "metadata": {"seq": event.seq, "salt": event.salt,
                                 "commitment": event.commitment, "envelope": event.payload},
                    "previous_hash": event.prev_hash, "event_hash": event.entry_hash,
                    "blockchain_tx_hash": None,
                }, f"append audit event {event.event_type}")
                return event
            except PersistenceError:
                # Another writer may have advanced the head. Retry only when the persisted head changed;
                # genuine database/permission errors surface immediately.
                latest = self._persisted_events(case_id)
                latest_head = (latest[-1].seq, latest[-1].entry_hash) if latest else (0, ZERO)
                if latest_head == (seq - 1, prev):
                    raise
        raise PersistenceError("could not append audit event: concurrent head change")

    def events(self, case_id: str) -> list[AuditEvent]:
        return self._persisted_events(case_id)

    def unanchored_heads(self) -> list[tuple[str, int, str]]:
        out = []
        for case_id in list(self._case_ids.values()):
            if case_id in self._never_anchor:
                continue
            try:
                events, anchors = self._persisted_events(case_id), self._persisted_anchors(case_id)
            except PersistenceError:
                continue
            anchored = max((anchor.seq for anchor in anchors), default=0)
            if events and events[-1].seq > anchored:
                out.append((case_id, events[-1].seq, events[-1].entry_hash))
        return out

    def save_anchor(self, rec: AnchorRecord) -> None:
        with self._lock:
            anchors = self._persisted_anchors(rec.case_id)
            if any(anchor.seq == rec.seq and anchor.head == rec.head for anchor in anchors):
                return
            self._append_row({
                "report_id": report_row_id(rec.case_id), "event_type": ANCHOR_EVENT,
                "actor_role": "system",
                "metadata": {"seq": rec.seq, "block_number": rec.block_number,
                             **({} if self._real_chain else {"offline_test_chain": True})},
                "previous_hash": rec.head, "event_hash": rec.head,
                "blockchain_tx_hash": (rec.tx_hash or None) if self._real_chain else None,
            }, "record audit anchor")

    def anchors(self, case_id: str) -> list[AnchorRecord]:
        return self._persisted_anchors(case_id)


class UnavailableAuditRepository:
    """Fail-closed audit adapter used when persisted audit rows cannot be read."""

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
