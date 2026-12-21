import hashlib
import json
import re

from dataclasses import dataclass

from app.chain.semaphore import ProofIn, SemaphoreClient
from app.chain.signals import (SNARK_SCALAR_FIELD, bytes32_text, message_text,
                               valid_ticket, submission_scope)
from app.chain.web3_client import revert_reason
from app.chain.zk_repo import Member, PostgresZkRepository, ZkRepository


class ProofRejected(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class EnrollmentRejected(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ValidatedProof:
    nullifier: int
    scope_text: str
    tx_hash: str


@dataclass(frozen=True)
class GroupView:
    group_id: int
    members: list[int]
    root: int
    onchain_root: int


class ZkService:
    def __init__(self, semaphore, repo: ZkRepository, group_id: int):
        if isinstance(repo, PostgresZkRepository) and not isinstance(semaphore, SemaphoreClient):
            raise ValueError("Persistent verification requires the Semaphore contract client")
        self._sem = semaphore
        self._repo = repo
        self._group_id = group_id

    @property
    def live(self) -> bool:
        return isinstance(self._repo, PostgresZkRepository)

    def redeem(self, code: str) -> bool:
        return self.live and len(code) == 43 and self._repo.redeem(self._group_id, code)

    def receipt_matches(self, case) -> bool:
        if not self.live or not case.proof_tx or not case.nullifier or not case.nullifier.isdecimal():
            return False
        return self._repo.confirmed(self._group_id, case.case_id, int(case.nullifier), case.proof_tx,
                                    hashlib.sha256(case.raw_payload.encode()).digest())

    def enroll(self, commitment: int) -> Member:
        if not 0 < commitment < SNARK_SCALAR_FIELD:
            raise EnrollmentRejected("bad_commitment")
        if self._repo.has_commitment(commitment):
            raise EnrollmentRejected("already_enrolled")
        try:
            added = self._sem.add_member(self._group_id, commitment)
        except Exception as exc:
            raise EnrollmentRejected(revert_reason(exc)) from exc
        if added.commitment != commitment:
            raise EnrollmentRejected("enrollment_failed")
        member = Member(index=added.index, commitment=added.commitment, root=added.root, tx_hash=added.tx_hash)
        self._repo.add_member(member)
        return member

    def group(self) -> GroupView:
        members = self._repo.members()
        return GroupView(
            group_id=self._group_id,
            members=[m.commitment for m in members],
            root=members[-1].root if members else 0,
            onchain_root=self._sem.root(self._group_id),
        )

    def verify_submission(self, proof: ProofIn, payload_text: str,
                          allowed_scope_texts: list[str], kind: str, *, case_ref=None, ticket_key=None) -> ValidatedProof:
        if self.live:
            if not ticket_key or not case_ref or kind not in ("complaint", "challenge"):
                raise ProofRejected("verification_unavailable")
            try:
                ticket = json.loads(payload_text)["client_nonce"]
                if not isinstance(ticket, str):
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                raise ProofRejected("invalid_ticket") from None
            if kind == "challenge" and len(allowed_scope_texts) != 1:
                raise ProofRejected("scope_mismatch")
            target = "complaint" if kind == "complaint" else allowed_scope_texts[0]
            if not valid_ticket(ticket_key, target, ticket):
                raise ProofRejected("proof_expired")
            if kind == "complaint":
                allowed_scope_texts = [submission_scope(ticket)]
            if not 0 < proof.nullifier < SNARK_SCALAR_FIELD or proof.merkle_tree_depth != 16:
                raise ProofRejected("invalid_proof")
        if proof.message != bytes32_text(message_text(payload_text)):
            raise ProofRejected("message_mismatch")
        scope_text = next((s for s in allowed_scope_texts if bytes32_text(s) == proof.scope), None)
        if scope_text is None:
            raise ProofRejected("scope_mismatch")
        if not self.live and self._repo.nullifier_used(proof.nullifier):
            raise ProofRejected("replay")
        try:
            if self.live:
                view = self.group()
                if (len(view.members) < 2 or not view.root or view.root != view.onchain_root
                        or proof.merkle_tree_root != view.root):
                    raise ProofRejected("unknown_root")
            if self._sem.verify(self._group_id, proof) is not True:
                raise ProofRejected("invalid_proof")
            if self.live:
                if not valid_ticket(ticket_key, target, ticket):
                    raise ProofRejected("proof_expired")
                if not self._repo.reserve(proof, kind, self._group_id, case_ref,
                                          hashlib.sha256(payload_text.encode()).digest()):
                    raise ProofRejected("replay")
            tx_hash = self._sem.validate(self._group_id, proof)
            if self.live:
                if not tx_hash or not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash):
                    raise ProofRejected("verification_unavailable")
                self._repo.confirm(proof.nullifier, tx_hash)
        except ProofRejected:
            raise
        except Exception as exc:
            raise ProofRejected(revert_reason(exc)) from exc
        if not self.live:
            self._repo.save_nullifier(proof.nullifier, proof.scope, proof.message, kind, tx_hash)
        return ValidatedProof(nullifier=proof.nullifier, scope_text=scope_text, tx_hash=tx_hash)
