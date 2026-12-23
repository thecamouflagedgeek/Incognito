"""Private encrypted-object storage for the vault.

Two explicit providers:
  * ``LocalVaultStorage`` — development/test only: writes ciphertext files under an explicitly
    configured directory. It is labelled as non-production so it can never silently stand in for
    persistent private cloud storage.
  * ``SupabaseVaultStorage`` — production path: private Supabase Storage bucket (no public URLs),
    server-generated object paths, ciphertext bytes only.

There is deliberately no in-memory fallback: if no storage is configured, vault writes fail closed.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Protocol

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


class VaultStorageError(RuntimeError):
    pass


def _check_id(value: str, what: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.match(value):
        raise VaultStorageError(f"invalid {what}")
    return value


class VaultStorage(Protocol):
    provider: str
    production: bool

    def put(self, case_id: str, evidence_id: str, ciphertext: bytes, mime: str) -> str: ...
    def get(self, case_id: str, evidence_id: str) -> bytes: ...
    def delete(self, case_id: str, evidence_id: str) -> None: ...


class LocalVaultStorage:
    """Explicit development storage. Not encrypted at rest beyond the client ciphertext itself."""

    provider = "local_dev"
    production = False

    def __init__(self, root: str | Path):
        if not root:
            raise VaultStorageError("local vault storage needs an explicit directory")
        self._root = Path(root).resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    def _path(self, case_id: str, evidence_id: str) -> Path:
        case_id = _check_id(case_id, "case id")
        evidence_id = _check_id(evidence_id, "evidence id")
        base = (self._root / case_id).resolve()
        target = (base / f"{evidence_id}.ciphertext").resolve()
        if base != self._root and self._root not in base.parents:
            raise VaultStorageError("unsafe storage path")
        if target.parent != base:
            raise VaultStorageError("unsafe storage path")
        return target

    def put(self, case_id: str, evidence_id: str, ciphertext: bytes, mime: str) -> str:
        target = self._path(case_id, evidence_id)
        if target.exists():
            raise VaultStorageError("evidence object already exists")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(ciphertext)
        os.replace(tmp, target)
        return f"local_dev://{case_id}/{evidence_id}"

    def get(self, case_id: str, evidence_id: str) -> bytes:
        target = self._path(case_id, evidence_id)
        if not target.exists():
            raise VaultStorageError("evidence object not found")
        return target.read_bytes()

    def delete(self, case_id: str, evidence_id: str) -> None:
        try:
            target = self._path(case_id, evidence_id)
        except VaultStorageError:
            return
        if target.exists():
            target.unlink()


class SupabaseVaultStorage:
    """Private Supabase Storage bucket. Objects are client-encrypted ciphertext and never public."""

    provider = "supabase"
    production = True

    def __init__(self, repo: Any):
        self._repo = repo

    def put(self, case_id: str, evidence_id: str, ciphertext: bytes, mime: str) -> str:
        return self._repo.save_vault_object(case_id, evidence_id, mime, ciphertext)

    def get(self, case_id: str, evidence_id: str) -> bytes:
        return self._repo.vault_object(case_id, evidence_id)

    def delete(self, case_id: str, evidence_id: str) -> None:
        self._repo.delete_vault_object(case_id, evidence_id)


class UnavailableVaultStorage:
    provider = "unavailable"
    production = False

    def __init__(self, reason: str):
        self.reason = reason

    def _fail(self):
        raise VaultStorageError(self.reason)

    def put(self, case_id: str, evidence_id: str, ciphertext: bytes, mime: str) -> str:
        self._fail()

    def get(self, case_id: str, evidence_id: str) -> bytes:
        self._fail()

    def delete(self, case_id: str, evidence_id: str) -> None:
        return None
