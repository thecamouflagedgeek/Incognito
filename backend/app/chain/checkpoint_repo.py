"""Storage for signed audit checkpoints (append-only)."""
from __future__ import annotations

import threading
from typing import Any

from app.core.supabase_repo import PersistenceError, row_id
from app.chain.hashing import canonical_bytes


class InMemoryCheckpointRepository:
    def __init__(self):
        self._lock = threading.Lock()
        self._by_case: dict[str, list[dict]] = {}

    def add(self, checkpoint: dict) -> None:
        with self._lock:
            self._by_case.setdefault(checkpoint["case_id"], []).append(dict(checkpoint))

    def list(self, case_id: str) -> list[dict]:
        return list(self._by_case.get(case_id, []))

    def dump(self) -> dict:
        with self._lock:
            return {k: list(v) for k, v in self._by_case.items()}

    def load(self, data: dict) -> None:
        with self._lock:
            self._by_case = {k: list(v) for k, v in (data or {}).items()}


class SupabaseCheckpointRepository:
    """Checkpoints in the additive ``audit_checkpoints`` table (migration 0060)."""

    def __init__(self, repo):
        self._repo = repo

    def add(self, checkpoint: dict) -> None:
        cid = row_id("checkpoint", f"{checkpoint['case_id']}:{checkpoint['key_id']}:{checkpoint['seq']}:{checkpoint['created_at']}")
        self._repo._run(self._repo.client.table("audit_checkpoints").insert({
            "id": cid,
            "case_id": checkpoint["case_id"],
            "seq": checkpoint["seq"],
            "head": checkpoint["head"],
            "key_id": checkpoint["key_id"],
            "algorithm": checkpoint["algorithm"],
            "version": checkpoint["version"],
            "created_at": checkpoint["created_at"],
            "checkpoint_sha256": __import__("hashlib").sha256(canonical_bytes(checkpoint)).hexdigest(),
            "signature": checkpoint["signature"],
        }), "save audit checkpoint")

    def list(self, case_id: str) -> list[dict]:
        rows = self._repo._run(
            self._repo.client.table("audit_checkpoints").select("*").eq("case_id", case_id).order("seq"),
            "load audit checkpoints")
        return [{
            "version": r["version"], "algorithm": r["algorithm"], "key_id": r["key_id"],
            "case_id": r["case_id"], "seq": r["seq"], "head": r["head"],
            "created_at": r["created_at"], "signature": r["signature"],
        } for r in rows]


class UnavailableCheckpointRepository:
    def add(self, checkpoint: dict) -> None:
        raise PersistenceError("checkpoint store unavailable")

    def list(self, case_id: str) -> list[dict]:
        return []


class CheckpointService:
    """Creates and lists signed checkpoints over the current verified audit-chain head."""

    def __init__(self, repo, signer=None, trusted_keys: dict | None = None):
        self.repo = repo
        self.signer = signer
        self.trusted_keys = dict(trusted_keys or {})

    def list(self, case_id: str) -> list[dict]:
        return self.repo.list(case_id)

    def create(self, case_id: str, chain) -> dict:
        if self.signer is None:
            raise PersistenceError("audit checkpoint signing key is not configured")
        events = chain.verifier.events(case_id)
        if not events:
            raise PersistenceError("no audit events exist to checkpoint")
        last = events[-1]
        checkpoint = self.signer.sign(case_id, last.seq, last.entry_hash)
        self.repo.add(checkpoint)
        return checkpoint

    def trusted_public_keys(self) -> list[dict]:
        keys = dict(self.trusted_keys)
        if self.signer is not None and self.signer.key_id not in keys:
            keys[self.signer.key_id] = self.signer.trusted_key()
        return [{"key_id": k.key_id, "algorithm": k.algorithm, "public_key_pem": k.public_key_pem,
                 "status": k.status} for k in keys.values()]
