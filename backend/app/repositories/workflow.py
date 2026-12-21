"""Repository interface for workflow state.

The existing SupabaseRepository (app/core/supabase_repo.py) stays unchanged. SupabaseWorkflowRepository adapts it to
this interface. InMemoryWorkflowRepository is a full in-memory implementation for development and tests.
"""
from __future__ import annotations

import copy
from typing import Any, Protocol, runtime_checkable

from app.core.supabase_repo import LoadedState


@runtime_checkable
class WorkflowRepository(Protocol):
    def load(self) -> LoadedState: ...

    def save_report(self, case) -> None: ...

    def save_evidence(self, case_id: str, evidence_id: str, mime: str, size: int, sha256_hex: str,
                      content: bytes) -> str: ...

    def evidence_content(self, case_id: str, evidence_id: str) -> bytes: ...

    def save_challenge(self, case_id: str, ch, replaced: bool = False) -> None: ...

    def save_invitation(self, inv) -> None: ...

    def insert_message(self, case_id: str, msg) -> None: ...

    def save_correlation(self, case_a: str, case_b: str, score: float, method: str) -> None: ...


class SupabaseWorkflowRepository:
    """Adapter that exposes the existing SupabaseRepository through the repository interface."""

    def __init__(self, repo):
        self._repo = repo

    @property
    def client(self):
        return self._repo.client

    def __getattr__(self, name: str) -> Any:
        # SupabaseAuditRepository and existing callers still use helper attributes on the stored repository.
        return getattr(self._repo, name)

    def load(self) -> LoadedState:
        return self._repo.load()

    def save_report(self, case) -> None:
        self._repo.save_report(case)

    def save_evidence(self, case_id: str, evidence_id: str, mime: str, size: int, sha256_hex: str,
                      content: bytes) -> str:
        return self._repo.save_evidence(case_id, evidence_id, mime, size, sha256_hex, content)

    def evidence_content(self, case_id: str, evidence_id: str) -> bytes:
        return self._repo.evidence_content(case_id, evidence_id)

    def save_challenge(self, case_id: str, ch, replaced: bool = False) -> None:
        self._repo.save_challenge(case_id, ch, replaced)

    def save_invitation(self, inv) -> None:
        self._repo.save_invitation(inv)

    def insert_message(self, case_id: str, msg) -> None:
        self._repo.insert_message(case_id, msg)

    def save_correlation(self, case_a: str, case_b: str, score: float, method: str) -> None:
        self._repo.save_correlation(case_a, case_b, score, method)


class InMemoryWorkflowRepository:
    """In-memory workflow repository for development and tests. No network, no database."""

    def __init__(self) -> None:
        self._reports: dict[str, dict] = {}
        self._evidence: dict[tuple[str, str], dict] = {}
        self._blobs: dict[tuple[str, str], bytes] = {}
        self._challenges: dict[str, list[dict]] = {}
        self._messages: dict[str, list[dict]] = {}
        self._invitations: dict[str, dict] = {}
        self._correlations: dict[tuple[str, str], dict] = {}

    def load(self) -> LoadedState:
        out = LoadedState()
        out.reports = [copy.deepcopy(r) for r in self._reports.values()]
        for (case_id, _), e in self._evidence.items():
            out.evidence.setdefault(case_id, []).append(copy.deepcopy(e))
        out.challenges = copy.deepcopy(self._challenges)
        out.messages = copy.deepcopy(self._messages)
        out.invitations = [copy.deepcopy(inv) for inv in self._invitations.values()]
        return out

    def save_report(self, case) -> None:
        self._reports[case.case_id] = {
            "case_id": case.case_id,
            "token_hash": case.token_hash,
            "raw_payload": case.raw_payload,
            "status": case.status,
            "created_at": case.created_at,
            "committee": [m["member_id"] for m in case.committee],
            "investigator_id": case.investigator_id,
            "revoked_ids": list(case.revoked_ids),
            "nullifier": case.nullifier,
            "proof_tx": case.proof_tx,
            "severity": copy.deepcopy(case.severity),
            "integrity_flags": list(case.integrity_flags),
            "subject_ref": case.subject_ref,
            "fingerprint": case.fingerprint,
            "resolution": copy.deepcopy(case.resolution),
            "reflection": copy.deepcopy(case.reflection),
            "evidence_names": {e.evidence_id: e.name for e in case.evidence},
        }

    def save_evidence(self, case_id: str, evidence_id: str, mime: str, size: int, sha256_hex: str,
                      content: bytes) -> str:
        self._evidence[(case_id, evidence_id)] = {
            "evidence_id": evidence_id, "mime": mime, "size": size, "sha256": sha256_hex,
        }
        self._blobs[(case_id, evidence_id)] = bytes(content)
        return f"memory://{case_id}/{evidence_id}"

    def evidence_content(self, case_id: str, evidence_id: str) -> bytes:
        return self._blobs[(case_id, evidence_id)]

    def save_challenge(self, case_id: str, ch, replaced: bool = False) -> None:
        items = self._challenges.setdefault(case_id, [])
        row = {
            "challenge_id": ch.challenge_id, "member_id": ch.member_id, "reason": ch.reason,
            "explanation": ch.explanation, "status": ch.status, "proof_tx": ch.proof_tx, "at": ch.at,
            "reviewer_id": ch.reviewer_id, "rationale": ch.rationale, "decided_at": ch.decided_at,
        }
        for index, existing in enumerate(items):
            if existing["challenge_id"] == ch.challenge_id:
                items[index] = row
                return
        items.append(row)

    def save_invitation(self, inv) -> None:
        self._invitations[inv.invitation_id] = {
            "invitation_id": inv.invitation_id, "case_id": inv.case_id, "code_hash": inv.code_hash,
            "context": inv.context, "alias": inv.alias, "response": inv.response,
            "invited_at": inv.invited_at, "responded_at": inv.responded_at,
        }

    def insert_message(self, case_id: str, msg) -> None:
        self._messages.setdefault(case_id, []).append({
            "message_id": msg.message_id, "sender": msg.sender, "text": msg.text, "at": msg.at,
        })

    def save_correlation(self, case_a: str, case_b: str, score: float, method: str) -> None:
        a, b = ordered_pair(case_a, case_b)
        self._correlations[(a, b)] = {"case_a": a, "case_b": b, "score": float(score), "method": method}


def ordered_pair(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a < b else (b, a)
